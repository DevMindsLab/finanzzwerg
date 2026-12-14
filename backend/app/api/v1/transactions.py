from collections.abc import Iterator
import csv
import io
import json
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session, joinedload

from app.api.deps import DB, AuthContext, CurrentUser, get_auth_context, require_owned_category
from app.models.transaction import Transaction, TransactionStatus
from app.models.user import User
from app.schemas.rule import RuleCreate
from app.schemas.transaction import (
    BulkCategorize,
    BulkCategorizeResult,
    InboxCountResult,
    TransactionCategorize,
    TransactionListResponse,
    TransactionListResponseWithRaw,
    TransactionManualCreate,
    TransactionResponse,
    TransactionResponseWithRaw,
    TransactionUpdate,
)
from app.services.agent_writes import agent_token, agent_transaction, audit_rows, capture_rule, capture_transaction
from app.services.limits_service import check_bulk, check_daily_writes, check_delete
from app.services.lock_order import lock_rows
from app.services.rule_service import rule_service
from app.services.transaction_service import transaction_service

router = APIRouter()

# Export cap: if the filter matches more than this, the request is refused.
EXPORT_ROW_LIMIT = 50_000


def _export_too_large_detail(row_limit: int) -> str:
    return f"Export exceeds the limit of {row_limit} rows. Narrow the filter."

# Fixed, documented column order of the CSV export. Dates are ISO (YYYY-MM-DD),
# amounts signed with a decimal point, raw_data is JSON text ("" when null).
EXPORT_CSV_COLUMNS = ["id", "date", "amount", "description", "category_id", "status", "raw_data"]


def _csv_stream(txns) -> Iterator[str]:
    """RFC 4180 CSV stream: header row, quoted fields, UTF-8 without BOM."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(EXPORT_CSV_COLUMNS)
    yield buf.getvalue()
    for t in txns:
        buf.seek(0)
        buf.truncate()
        writer.writerow([
            t.id,
            t.date.isoformat(),
            str(t.amount),
            t.description,
            "" if t.category_id is None else t.category_id,
            t.status.value,
            json.dumps(t.raw_data) if t.raw_data is not None else "",
        ])
        yield buf.getvalue()


# The declared shape is the list with raw_data; the service only sets raw_data
# on the items when include_raw is asked for, and exclude_unset keeps every
# unset field out of the flag-less response.
@router.get(
    "/",
    response_model=TransactionListResponseWithRaw,
    response_model_exclude_unset=True,
    summary="List the user's transactions, filtered and paged",
    operation_id="transactions_list",
)
def list_transactions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    status: TransactionStatus | None = None,
    category_id: int | None = None,
    search: str | None = Query(default=None, max_length=200),
    date_from: date | None = None,
    date_to: date | None = None,
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    transaction_type: str | None = Query(default=None, pattern="^(income|expense)$"),
    sort: str = Query(default="date:desc", pattern="^(date|amount|description|id)(:(asc|desc))?$"),
    include_raw: bool = Query(
        default=False,
        description="Also return each item's raw_data: the imported CSV row as the parser read it (null for manual entries).",
    ),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    return transaction_service.get_list(
        db,
        current_user.id,
        page=page,
        page_size=page_size,
        status=status,
        category_id=category_id,
        search=search,
        date_from=date_from,
        date_to=date_to,
        amount_min=amount_min,
        amount_max=amount_max,
        transaction_type=transaction_type,
        sort=sort,
        include_raw=include_raw,
    )


@router.post(
    "/",
    response_model=TransactionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a transaction by hand",
    operation_id="transactions_create",
)
def create_transaction(
    data: TransactionManualCreate,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if data.category_id is not None:
        require_owned_category(db, data.category_id, ctx.user.id)
    if ctx.actor == "user":
        return transaction_service.create_manual(db, data, ctx.user.id)
    # Agents: the transaction and its audit entry are one transaction (agent_writes).
    with agent_transaction(db, ctx) as session:
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
        txn = transaction_service.create_manual(session, data, ctx.user.id)
        audit_rows(session, ctx, request, "transaction.create", "transaction", [(txn.id, None, capture_transaction(txn))])
    return txn


@router.get(
    "/inbox",
    response_model=TransactionListResponse,
    summary="List the uncategorized transactions",
    operation_id="transactions_inbox",
)
def get_inbox(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    search: str | None = Query(default=None, max_length=200),
    date_from: date | None = None,
    date_to: date | None = None,
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    transaction_type: str | None = Query(default=None, pattern="^(income|expense)$"),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    return transaction_service.get_list(
        db,
        current_user.id,
        page=page,
        page_size=page_size,
        status=TransactionStatus.UNCATEGORIZED,
        search=search,
        date_from=date_from,
        date_to=date_to,
        amount_min=amount_min,
        amount_max=amount_max,
        transaction_type=transaction_type,
    )


@router.get(
    "/inbox/count",
    response_model=InboxCountResult,
    summary="Count the uncategorized transactions",
    operation_id="transactions_inbox_count",
)
def get_inbox_count(db: Session = DB, current_user: User = CurrentUser):
    return {"count": transaction_service.get_inbox_count(db, current_user.id)}


# Declared before the dynamic /{txn_id} route, so "export" is never parsed as a
# transaction id.
@router.get(
    "/export",
    responses={
        200: {
            "description": "The matching transactions, newest first: a JSON array whose items carry raw_data, or a CSV attachment.",
            "model": list[TransactionResponseWithRaw],
            "content": {"text/csv": {"schema": {"type": "string"}}},
        },
        413: {
            "description": "The filter matches more rows than the export cap allows.",
            "content": {"application/json": {"example": {"detail": _export_too_large_detail(EXPORT_ROW_LIMIT)}}},
        },
    },
    summary="Export the matching transactions as CSV or JSON",
    operation_id="transactions_export",
)
def export_transactions(
    format: str = Query(default="csv", pattern="^(json|csv)$"),
    status: TransactionStatus | None = None,
    category_id: int | None = None,
    search: str | None = Query(default=None, max_length=200),
    date_from: date | None = None,
    date_to: date | None = None,
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    transaction_type: str | None = Query(default=None, pattern="^(income|expense)$"),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    # The category is joined in: the JSON path serialises it for every row and
    # would otherwise lazy-load it per distinct category.
    q = transaction_service.get_filtered_query(
        db,
        current_user.id,
        status=status,
        category_id=category_id,
        search=search,
        date_from=date_from,
        date_to=date_to,
        amount_min=amount_min,
        amount_max=amount_max,
        transaction_type=transaction_type,
    ).options(joinedload(Transaction.category))

    # Count first, then stream: a filter that matches too much is refused
    # before a single row leaves the database.
    count = q.count()
    if count > EXPORT_ROW_LIMIT:
        raise HTTPException(status_code=413, detail=_export_too_large_detail(EXPORT_ROW_LIMIT))

    q = q.order_by(Transaction.date.desc(), Transaction.id.desc())

    if format == "json":
        items = [TransactionResponseWithRaw.model_validate(t).model_dump(mode="json") for t in q.all()]
        return JSONResponse(content=items)

    # The row cap above bounds memory, so rows are materialised here and the
    # response streams chunk-wise. A server-side cursor (yield_per) would keep
    # its transaction open after the stream and block later table locks.
    return StreamingResponse(
        _csv_stream(q.all()),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="transactions.csv"'},
    )


@router.get(
    "/{txn_id}",
    response_model=TransactionResponse,
    summary="Get one transaction",
    operation_id="transactions_get",
)
def get_transaction(txn_id: int, db: Session = DB, current_user: User = CurrentUser):
    txn = transaction_service.get_by_id(db, txn_id, current_user.id)
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return txn


@router.patch(
    "/{txn_id}",
    response_model=TransactionResponse,
    summary="Update a transaction",
    operation_id="transactions_update",
)
def update_transaction(
    txn_id: int,
    data: TransactionUpdate,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if "category_id" in data.model_fields_set and data.category_id is not None:
        require_owned_category(db, data.category_id, ctx.user.id)
    if ctx.actor == "user":
        txn = transaction_service.update(db, txn_id, data, ctx.user.id)
    else:
        with agent_transaction(db, ctx) as session:
            txn = transaction_service.get_by_id(session, txn_id, ctx.user.id)
            if txn is not None:
                check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
                before = capture_transaction(txn)
                txn = transaction_service.update(session, txn_id, data, ctx.user.id)
                after = capture_transaction(txn)
                # Nothing changed, so there is nothing to record (as with a categorize).
                if after != before:
                    audit_rows(session, ctx, request, "transaction.update", "transaction", [(txn_id, before, after)])
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return txn


def _auto_rule(data: TransactionCategorize) -> RuleCreate | None:
    """The rule a categorize request asks for — validated before anything is written."""
    if not (data.create_rule and data.rule_pattern):
        return None
    try:
        rule_create = RuleCreate(
            name=f"Auto: {data.rule_pattern[:80]}",
            pattern=data.rule_pattern,
            category_id=data.category_id,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[
                {"type": err["type"], "loc": ["body", *err["loc"]], "msg": err["msg"], "input": err["input"]}
                for err in exc.errors()
            ],
        ) from exc
    # Auto rules match as substrings, so the pattern is plain text: no regex
    # check here. Should the rule later be switched to match_type "regex", the
    # rule service validates the pattern at that point.
    return rule_create


@router.post(
    "/{txn_id}/categorize",
    response_model=TransactionResponse,
    summary="Categorize a transaction, optionally with a new rule",
    operation_id="transactions_categorize",
)
def categorize_transaction(
    txn_id: int,
    data: TransactionCategorize,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    require_owned_category(db, data.category_id, ctx.user.id)
    # The rule is validated first: an unusable pattern must leave the
    # transaction uncategorized instead of half-applying the request.
    rule_create = _auto_rule(data)
    if ctx.actor == "user":
        txn = transaction_service.categorize(db, txn_id, data, ctx.user.id)
        if not txn:
            raise HTTPException(status_code=404, detail="Transaction not found.")
        if rule_create is not None:
            rule_service.create(db, rule_create, ctx.user.id)
        return txn
    with agent_transaction(db, ctx) as session:
        txn = transaction_service.get_by_id(session, txn_id, ctx.user.id)
        if not txn:
            raise HTTPException(status_code=404, detail="Transaction not found.")
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1 + (rule_create is not None))
        before = capture_transaction(txn)
        txn = transaction_service.categorize(session, txn_id, data, ctx.user.id)
        after = capture_transaction(txn)
        # Already in that category and status: nothing changed, so there is nothing to record.
        if after != before:
            audit_rows(session, ctx, request, "transaction.categorize", "transaction", [(txn_id, before, after)])
        if rule_create is not None:
            rule = rule_service.create(session, rule_create, ctx.user.id)
            audit_rows(session, ctx, request, "rule.create", "rule", [(rule.id, None, capture_rule(rule))])
    return txn


@router.post(
    "/bulk-categorize",
    response_model=BulkCategorizeResult,
    summary="Categorize several transactions at once",
    operation_id="transactions_bulk_categorize",
)
def bulk_categorize(
    data: BulkCategorize,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    require_owned_category(db, data.category_id, ctx.user.id)
    if ctx.actor == "user":
        return {"updated": transaction_service.bulk_categorize(db, data, ctx.user.id)}
    with agent_transaction(db, ctx) as session:
        # The lock order (lock_order.py): the rows of the request are locked, ascending by id, before they are
        # read for the entries — held until the commit, so the before-states are the committed ones.
        lock_rows(session, Transaction, Transaction.user_id == ctx.user.id, Transaction.id.in_(data.transaction_ids))
        # The bulk UPDATE bypasses the identity map, so the rows are read before
        # and (expired, fresh) after it for the audit entries.
        token = agent_token(session, ctx)
        check_bulk(token, len(data.transaction_ids))
        owned = transaction_service.get_by_ids(session, data.transaction_ids, ctx.user.id)
        # Conservative: every owned id may change. The rows are written only for those that do.
        check_daily_writes(session, ctx.token_id, token, len(owned))
        before = [(t.id, capture_transaction(t)) for t in owned]
        updated = transaction_service.bulk_categorize(session, data, ctx.user.id, locked=True)
        session.expire_all()
        after = {t.id: capture_transaction(t) for t in transaction_service.get_by_ids(session, data.transaction_ids, ctx.user.id)}
        audit_rows(
            session, ctx, request, "transaction.categorize", "transaction", [(i, b, after[i]) for i, b in before if after[i] != b]
        )
    return {"updated": updated}


@router.delete(
    "/{txn_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a transaction",
    operation_id="transactions_delete",
)
def delete_transaction(txn_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    if ctx.actor == "user":
        deleted = transaction_service.delete(db, txn_id, ctx.user.id)
    else:
        with agent_transaction(db, ctx) as session:
            txn = transaction_service.get_by_id(session, txn_id, ctx.user.id)
            deleted = txn is not None
            if deleted:
                token = agent_token(session, ctx)
                check_delete(token)
                check_daily_writes(session, ctx.token_id, token, 1)
                before = capture_transaction(txn)
                transaction_service.delete(session, txn_id, ctx.user.id)
                audit_rows(session, ctx, request, "transaction.delete", "transaction", [(txn_id, before, None)])
    if not deleted:
        raise HTTPException(status_code=404, detail="Transaction not found.")
