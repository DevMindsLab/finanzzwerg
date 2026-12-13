"""
Import service — orchestrates CSV upload → parse → persist → rule-apply pipeline.
"""

import logging
from datetime import datetime, timezone

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.csv_parser import ParseResult, parse_csv
from app.models.import_job import ImportJob, ImportJobStatus
from app.models.transaction import Transaction
from app.schemas.import_job import CSVProfile, ImportJobResponse
from app.schemas.transaction import TransactionCreate
from app.services import lock_order
from app.services.rule_service import rule_service
from app.services.transaction_service import transaction_service

logger = logging.getLogger(__name__)


class ImportService:
    def get_all(self, db: Session, user_id: int) -> list[ImportJob]:
        return (
            db.query(ImportJob)
            .filter(ImportJob.user_id == user_id)
            .order_by(ImportJob.created_at.desc())
            .all()
        )

    def delete_all(self, db: Session, user_id: int) -> int:
        """The user's import history, in the lock order (services/lock_order.py): the transactions of those jobs are
        locked first. The bulk DELETE's referential action (transactions.import_job_id ON DELETE SET NULL) locks
        those rows while it holds the jobs — import_jobs, then transactions, the order an undo that locks an imported
        transaction and restores a deleted imported row (its INSERT takes the key-share lock on the job) takes in
        reverse; the two closed a cycle and PostgreSQL aborted one of them with a deadlock error."""
        lock_order.lock_rows(
            db,
            Transaction,
            Transaction.user_id == user_id,
            Transaction.import_job_id.in_(select(ImportJob.id).where(ImportJob.user_id == user_id)),
        )
        count = db.query(ImportJob).filter(ImportJob.user_id == user_id).count()
        db.query(ImportJob).filter(ImportJob.user_id == user_id).delete()
        db.commit()
        return count

    def get_by_id(self, db: Session, job_id: int, user_id: int) -> ImportJob | None:
        return db.query(ImportJob).filter(ImportJob.id == job_id, ImportJob.user_id == user_id).first()

    def create_job(self, db: Session, filename: str, profile: CSVProfile, user_id: int) -> ImportJob:
        job = ImportJob(
            filename=filename,
            status=ImportJobStatus.PENDING,
            csv_profile=profile.model_dump(),
            user_id=user_id,
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return job

    def process_job(self, db: Session, job_id: int, content: bytes) -> None:
        """Full pipeline: parse → deduplicate → persist → apply rules."""
        job = db.query(ImportJob).filter(ImportJob.id == job_id).first()
        if not job:
            logger.error("ImportJob %d not found", job_id)
            return

        user_id = job.user_id

        job.status = ImportJobStatus.PROCESSING
        db.commit()

        try:
            profile = CSVProfile(**job.csv_profile) if job.csv_profile else CSVProfile()
            result: ParseResult = parse_csv(content, profile)

            job.total_rows = result.total_rows

            if result.errors and not result.transactions:
                job.status = ImportJobStatus.FAILED
                job.error_message = "; ".join(result.errors[:5])[:1000]
                db.commit()
                return

            # Deduplicate
            new_txns: list[TransactionCreate] = []
            duplicates = 0
            hashes_in_file: set[str] = set()

            for parsed in result.transactions:
                if parsed.hash in hashes_in_file or transaction_service.exists_by_hash(db, parsed.hash, user_id):
                    duplicates += 1
                    continue

                try:
                    new_txns.append(
                        TransactionCreate(
                            user_id=user_id,
                            date=parsed.date,
                            amount=parsed.amount,
                            description=parsed.description,
                            import_job_id=job_id,
                            raw_data=parsed.raw_data,
                            hash=parsed.hash,
                        )
                    )
                except ValidationError as exc:
                    # A row the transaction schema refuses (an amount Numeric(12,2) cannot
                    # hold) is a row error like one the parser cannot read, not a failed job.
                    reasons = "; ".join(error["msg"].removeprefix("Value error, ") for error in exc.errors())
                    result.errors.append(f"Row {parsed.row}: {reasons}")
                    continue
                hashes_in_file.add(parsed.hash)

            # Persist
            if new_txns:
                txns = transaction_service.create_batch(db, new_txns)
                new_ids = [t.id for t in txns]
            else:
                new_ids = []

            job.processed_rows = len(new_txns)
            job.duplicate_rows = duplicates

            if result.errors:
                job.error_message = (
                    f"{len(result.errors)} row(s) skipped: " + "; ".join(result.errors[:3])
                )[:1000]

            # Apply rules
            if new_ids:
                categorized = rule_service.apply_rules_to_transactions(db, user_id, new_ids)
                logger.info(
                    "Job %d: %d new transactions, %d auto-categorized, %d duplicates",
                    job_id, len(new_txns), categorized, duplicates,
                )

            job.status = ImportJobStatus.COMPLETED
            job.completed_at = datetime.now(tz=timezone.utc)
            db.commit()

        except Exception as exc:
            logger.exception("ImportJob %d failed", job_id)
            # A failed flush leaves the session unusable until it is rolled
            # back; committing the FAILED state without this raised
            # PendingRollbackError and the job stayed "processing" forever.
            db.rollback()
            try:
                failed = db.query(ImportJob).filter(ImportJob.id == job_id).first()
                if failed:
                    failed.status = ImportJobStatus.FAILED
                    failed.error_message = str(exc)[:1000]
                    failed.completed_at = datetime.now(tz=timezone.utc)
                    db.commit()
            except Exception:
                db.rollback()
                logger.exception("ImportJob %d: could not persist the FAILED state", job_id)


import_service = ImportService()
