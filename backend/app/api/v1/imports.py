import os

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, UploadFile, status
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, CurrentUser, get_auth_context
from app.config import settings
from app.models.user import User
from app.schemas.import_job import CSVProfile, ImportJobResponse
from app.services.agent_writes import agent_token, agent_transaction, audit_rows
from app.services.limits_service import check_daily_writes
from app.services.import_service import import_service

router = APIRouter()

_READ_CHUNK_SIZE = 1024 * 1024
# Content-Length covers the whole multipart request, boundaries and part headers included.
ENVELOPE_ALLOWANCE = 64 * 1024


@router.get(
    "/",
    response_model=list[ImportJobResponse],
    summary="List the import jobs, newest first",
    operation_id="imports_list",
)
def list_import_jobs(db: Session = DB, current_user: User = CurrentUser):
    return import_service.get_all(db, current_user.id)


@router.delete(
    "/",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete the import history",
    operation_id="imports_clear_history",
)
def clear_import_history(db: Session = DB, current_user: User = CurrentUser):
    import_service.delete_all(db, current_user.id)


@router.get("/{job_id}", response_model=ImportJobResponse, summary="Get one import job", operation_id="imports_get")
def get_import_job(job_id: int, db: Session = DB, current_user: User = CurrentUser):
    job = import_service.get_by_id(db, job_id, current_user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Import job not found.")
    return job


# A plain def, not async: FastAPI runs it in the threadpool, so its synchronous database work — the wait for the
# acting token's row lock included (agent_writes) — stays off the event loop. As an async endpoint it froze every
# request of every user for as long as another write of the token held the lock.
@router.post(
    "/upload",
    response_model=ImportJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload a CSV file and start an import job",
    operation_id="imports_upload",
)
def upload_csv(
    request: Request,
    file: UploadFile,
    background_tasks: BackgroundTasks,
    delimiter: str = ",",
    encoding: str = "utf-8",
    skip_rows: int = 0,
    date_column: str = "date",
    date_format: str = "%Y-%m-%d",
    amount_column: str = "amount",
    debit_column: str | None = None,
    credit_column: str | None = None,
    decimal_separator: str = ".",
    thousands_separator: str = "",
    description_columns: str = "description",
    description_join: str = " | ",
    negate_amount: bool = False,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only .csv files are accepted.",
        )

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    try:
        declared_length = int(request.headers.get("content-length", ""))
    except ValueError:
        declared_length = 0
    if declared_length > max_bytes + ENVELOPE_ALLOWANCE:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"File exceeds the {settings.MAX_UPLOAD_SIZE_MB} MB limit.",
        )

    chunks: list[bytes] = []
    received = 0
    while chunk := file.file.read(_READ_CHUNK_SIZE):  # the spooled file, read synchronously like the rest of the endpoint
        received += len(chunk)
        if received > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"File exceeds the {settings.MAX_UPLOAD_SIZE_MB} MB limit.",
            )
        chunks.append(chunk)
    content = b"".join(chunks)

    profile = CSVProfile(
        delimiter=delimiter,
        encoding=encoding,
        skip_rows=skip_rows,
        date_column=date_column,
        date_format=date_format,
        amount_column=amount_column,
        debit_column=debit_column or None,
        credit_column=credit_column or None,
        decimal_separator=decimal_separator,
        thousands_separator=thousands_separator,
        description_columns=[c.strip() for c in description_columns.split(",")],
        description_join=description_join,
        negate_amount=negate_amount,
    )

    # Only the file's name, for either separator: the browser may send a full path.
    # Cut to what import_jobs.filename holds (255 characters).
    file_name = os.path.basename(file.filename.replace("\\", "/"))[:255]
    if ctx.actor == "user":
        job = import_service.create_job(db, file_name, profile, ctx.user.id)
    else:
        # Only the start is the agent's write; the job itself runs later, on its own.
        with agent_transaction(db, ctx) as session:
            check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
            job = import_service.create_job(session, file_name, profile, ctx.user.id)
            audit_rows(session, ctx, request, "import.start", "import_job", [(job.id, None, {"filename": file_name})])
    background_tasks.add_task(_run_import, job.id, content)
    return job


def _run_import(job_id: int, content: bytes) -> None:
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        import_service.process_job(db, job_id, content)
    finally:
        db.close()
