import math
from datetime import date
from decimal import Decimal

from sqlalchemy import case, extract, func
from sqlalchemy.orm import Query, Session, joinedload

from app.core.csv_parser import _compute_hash
from app.models.category import Category
from app.models.transaction import Transaction, TransactionStatus
from app.schemas.dashboard import CategoryBreakdown, MonthlyStats
from app.schemas.transaction import (
    BulkCategorize,
    TransactionCategorize,
    TransactionCreate,
    TransactionListResponseWithRaw,
    TransactionManualCreate,
    TransactionResponse,
    TransactionResponseWithRaw,
    TransactionUpdate,
)
from app.services.lock_order import lock_rows


class TransactionService:
    # ── Sorting ───────────────────────────────────────────────────────────────

    # Description sorts case-insensitively so "Banana" and "banana" group together.
    _SORT_COLUMNS = {
        "date": Transaction.date,
        "amount": Transaction.amount,
        "description": func.lower(Transaction.description),
        "id": Transaction.id,
    }

    def _order_clause(self, sort: str) -> tuple:
        """order_by clause for `field[:asc|desc]`; a bare field sorts ascending."""
        field, _, direction = sort.partition(":")
        column = self._SORT_COLUMNS[field]
        primary = column.desc() if direction == "desc" else column.asc()
        if field == "id":
            return (primary,)
        # Stable fallback on id so equal values keep a deterministic order.
        return (primary, Transaction.id.desc())

    # ── Filtering ─────────────────────────────────────────────────────────────

    def get_filtered_query(
        self,
        db: Session,
        user_id: int,
        *,
        status: TransactionStatus | None = None,
        category_id: int | None = None,
        search: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        amount_min: Decimal | None = None,
        amount_max: Decimal | None = None,
        transaction_type: str | None = None,
    ) -> Query:
        q = db.query(Transaction).filter(Transaction.user_id == user_id)

        if status:
            q = q.filter(Transaction.status == status)
        if category_id is not None:
            q = q.filter(Transaction.category_id == category_id)
        if search:
            q = q.filter(Transaction.description.ilike(f"%{search}%"))
        if date_from:
            q = q.filter(Transaction.date >= date_from)
        if date_to:
            q = q.filter(Transaction.date <= date_to)
        if amount_min is not None:
            q = q.filter(Transaction.amount >= amount_min)
        if amount_max is not None:
            q = q.filter(Transaction.amount <= amount_max)
        if transaction_type == "income":
            q = q.filter(Transaction.amount > 0)
        elif transaction_type == "expense":
            q = q.filter(Transaction.amount < 0)
        return q

    # ── CRUD ─────────────────────────────────────────────────────────────────

    def get_list(
        self,
        db: Session,
        user_id: int,
        *,
        page: int = 1,
        page_size: int = 50,
        status: TransactionStatus | None = None,
        category_id: int | None = None,
        search: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        amount_min: Decimal | None = None,
        amount_max: Decimal | None = None,
        transaction_type: str | None = None,
        sort: str = "date:desc",
        include_raw: bool = False,
    ) -> TransactionListResponseWithRaw:
        """The page; raw_data is set on the items only when include_raw is asked for."""
        q = (
            self.get_filtered_query(
                db,
                user_id,
                status=status,
                category_id=category_id,
                search=search,
                date_from=date_from,
                date_to=date_to,
                amount_min=amount_min,
                amount_max=amount_max,
                transaction_type=transaction_type,
            )
            .options(joinedload(Transaction.category))
        )

        total = q.count()
        items = q.order_by(*self._order_clause(sort)).offset((page - 1) * page_size).limit(page_size).all()

        def _item(t: Transaction) -> TransactionResponseWithRaw:
            # Built from the plain response's dump: every defaulted field of the
            # plain shape (e.g. the category's transaction_count) stays set.
            # raw_data is only passed when asked for, so the list route's
            # response_model_exclude_unset leaves it out otherwise.
            fields = TransactionResponse.model_validate(t).model_dump()
            if include_raw:
                fields["raw_data"] = t.raw_data
            return TransactionResponseWithRaw(**fields)

        return TransactionListResponseWithRaw(
            items=[_item(t) for t in items],
            total=total,
            page=page,
            page_size=page_size,
            pages=math.ceil(total / page_size) if total else 1,
        )

    def get_by_id(self, db: Session, txn_id: int, user_id: int) -> Transaction | None:
        return (
            db.query(Transaction)
            .options(joinedload(Transaction.category))
            .filter(Transaction.id == txn_id, Transaction.user_id == user_id)
            .first()
        )

    def get_by_ids(self, db: Session, txn_ids: list[int], user_id: int) -> list[Transaction]:
        """The user's transactions among `txn_ids`, by id; others are skipped."""
        if not txn_ids:
            return []
        return db.query(Transaction).filter(Transaction.id.in_(txn_ids), Transaction.user_id == user_id).order_by(Transaction.id).all()

    def create(self, db: Session, data: TransactionCreate) -> Transaction:
        txn = Transaction(**data.model_dump())
        db.add(txn)
        db.commit()
        db.refresh(txn)
        return txn

    def create_manual(self, db: Session, data: TransactionManualCreate, user_id: int) -> Transaction:
        """A manually entered transaction.

        It carries a hash over (date, amount, description) like a CSV row, so a
        later import of the same row is skipped as a duplicate instead of
        inserting a second transaction.

        The amount is quantised to two decimals first. The parser hashes the
        amount as its text reads after normalisation, keeping the decimal
        places: "12.50" hashes the same as this row, "12.5" does not.
        """
        amount = data.amount.quantize(Decimal("0.01"))
        txn = Transaction(
            user_id=user_id,
            date=data.date,
            amount=amount,
            description=data.description,
            category_id=data.category_id,
            status=TransactionStatus.CATEGORIZED if data.category_id is not None else TransactionStatus.UNCATEGORIZED,
            raw_data=None,
            hash=_compute_hash(data.date, amount, data.description),
        )
        db.add(txn)
        db.commit()
        db.refresh(txn)
        return txn

    def create_batch(self, db: Session, items: list[TransactionCreate]) -> list[Transaction]:
        txns = [Transaction(**item.model_dump()) for item in items]
        db.add_all(txns)
        db.commit()
        return txns

    # What the deduplication hash is made of (see app.core.csv_parser._compute_hash).
    _HASHED_FIELDS = frozenset({"date", "amount", "description"})

    def update(self, db: Session, txn_id: int, data: TransactionUpdate, user_id: int) -> Transaction | None:
        txn = self.get_by_id(db, txn_id, user_id)
        if not txn:
            return None
        changes = data.model_dump(exclude_unset=True)
        for field, value in changes.items():
            setattr(txn, field, value)
        # A row entered by hand carries the parser's hash so that a later import of
        # the same row is skipped (see create_manual); the hash follows an edit of
        # what it is made of. An imported row keeps its hash instead, whatever is
        # edited, so a re-import of its file still skips it.
        if txn.import_job_id is None and self._HASHED_FIELDS & changes.keys():
            txn.hash = _compute_hash(txn.date, txn.amount, txn.description)
        db.commit()
        db.refresh(txn)
        return txn

    def delete(self, db: Session, txn_id: int, user_id: int) -> bool:
        txn = db.query(Transaction).filter(Transaction.id == txn_id, Transaction.user_id == user_id).first()
        if not txn:
            return False
        db.delete(txn)
        db.commit()
        return True

    def categorize(
        self,
        db: Session,
        txn_id: int,
        data: TransactionCategorize,
        user_id: int,
    ) -> Transaction | None:
        txn = self.get_by_id(db, txn_id, user_id)
        if not txn:
            return None
        txn.category_id = data.category_id
        txn.status = TransactionStatus.CATEGORIZED
        db.commit()
        db.refresh(txn)
        return txn

    def bulk_categorize(self, db: Session, data: BulkCategorize, user_id: int, *, locked: bool = False) -> int:
        # Lock order (lock_order.py): the rows of the request, ascending by id, before the one UPDATE that changes
        # them — the order an undo locks transactions in, so the two never take the same rows in opposite orders.
        # `locked`: an agent's request locked them before it read its before-states (the router).
        if not locked:
            lock_rows(db, Transaction, Transaction.user_id == user_id, Transaction.id.in_(data.transaction_ids))
        updated = (
            db.query(Transaction)
            .filter(Transaction.id.in_(data.transaction_ids), Transaction.user_id == user_id)
            .update(
                {
                    "category_id": data.category_id,
                    "status": TransactionStatus.CATEGORIZED,
                },
                synchronize_session=False,
            )
        )
        db.commit()
        return updated

    def exists_by_hash(self, db: Session, txn_hash: str, user_id: int) -> bool:
        return (
            db.query(Transaction.id)
            .filter(Transaction.hash == txn_hash, Transaction.user_id == user_id)
            .first() is not None
        )

    def get_inbox_count(self, db: Session, user_id: int) -> int:
        result = (
            db.query(func.count(Transaction.id))
            .filter(Transaction.status == TransactionStatus.UNCATEGORIZED, Transaction.user_id == user_id)
            .scalar()
        )
        return result or 0

    # ── Dashboard ─────────────────────────────────────────────────────────────

    def get_monthly_stats(self, db: Session, year: int, month: int, user_id: int) -> MonthlyStats:
        rows = (
            db.query(Transaction.amount)
            .filter(
                Transaction.user_id == user_id,
                extract("year", Transaction.date) == year,
                extract("month", Transaction.date) == month,
                Transaction.status != TransactionStatus.IGNORED,
            )
            .all()
        )

        income = sum((r.amount for r in rows if r.amount > 0), Decimal("0"))
        expenses = sum((abs(r.amount) for r in rows if r.amount < 0), Decimal("0"))

        return MonthlyStats(
            year=year,
            month=month,
            income=income,
            expenses=expenses,
            balance=income - expenses,
            transaction_count=len(rows),
        )

    def get_monthly_history(self, db: Session, user_id: int, months: int = 12) -> list[MonthlyStats]:
        """Return stats for the last N calendar months (ending with the current one), oldest first."""
        today = date.today()
        # Month arithmetic on a running month index (year * 12 + month), so the
        # window start can underflow into the previous year.
        this_month = today.year * 12 + today.month - 1
        start_year, start_month = divmod(this_month - (months - 1), 12)
        end_year, end_month = divmod(this_month + 1, 12)
        rows = (
            db.query(
                extract("year", Transaction.date).label("year"),
                extract("month", Transaction.date).label("month"),
                func.sum(
                    case((Transaction.amount > 0, Transaction.amount), else_=0)
                ).label("income"),
                func.sum(
                    case((Transaction.amount < 0, func.abs(Transaction.amount)), else_=0)
                ).label("expenses"),
                func.count(Transaction.id).label("cnt"),
            )
            .filter(
                Transaction.user_id == user_id,
                Transaction.status != TransactionStatus.IGNORED,
                Transaction.date >= date(start_year, start_month + 1, 1),
                Transaction.date < date(end_year, end_month + 1, 1),  # exclusive: future-dated rows stay out
            )
            .group_by("year", "month")
            .order_by("year", "month")
            .all()
        )

        return [
            MonthlyStats(
                year=int(r.year),
                month=int(r.month),
                income=Decimal(str(r.income or 0)),
                expenses=Decimal(str(r.expenses or 0)),
                balance=Decimal(str(r.income or 0)) - Decimal(str(r.expenses or 0)),
                transaction_count=r.cnt,
            )
            for r in rows
        ]

    def get_category_breakdown(
        self,
        db: Session,
        year: int,
        month: int,
        user_id: int,
        income: bool = False,
    ) -> list[CategoryBreakdown]:
        rows = (
            db.query(
                Transaction.category_id,
                Category.name.label("category_name"),
                Category.color.label("category_color"),
                func.sum(func.abs(Transaction.amount)).label("total"),
                func.count(Transaction.id).label("cnt"),
            )
            .outerjoin(Category, Transaction.category_id == Category.id)
            .filter(
                Transaction.user_id == user_id,
                extract("year", Transaction.date) == year,
                extract("month", Transaction.date) == month,
                Transaction.status != TransactionStatus.IGNORED,
                Transaction.amount > 0 if income else Transaction.amount < 0,
            )
            .group_by(Transaction.category_id, Category.name, Category.color)
            .order_by(func.sum(func.abs(Transaction.amount)).desc())
            .all()
        )

        grand_total = sum(Decimal(str(r.total or 0)) for r in rows)

        return [
            CategoryBreakdown(
                category_id=r.category_id,
                category_name=r.category_name or "Uncategorized",
                category_color=r.category_color or "#6b7280",
                total=Decimal(str(r.total or 0)),
                transaction_count=r.cnt,
                percentage=float(Decimal(str(r.total or 0)) / grand_total * 100)
                if grand_total
                else 0.0,
            )
            for r in rows
        ]


transaction_service = TransactionService()
