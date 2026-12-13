from datetime import date
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.api.deps import DB, CurrentUser, require_owned_category
from app.models.transaction import TransactionStatus
from app.models.user import User
from app.schemas.rule import RuleCreate, pattern_error_detail, validate_auto_rule_pattern
from app.schemas.transaction import (
    BulkCategorize,
    TransactionCategorize,
    TransactionListResponse,
    TransactionResponse,
    TransactionUpdate,
)
from app.services.rule_service import rule_service
from app.services.transaction_service import transaction_service

router = APIRouter()


@router.get("/", response_model=TransactionListResponse)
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
    )


@router.get("/inbox", response_model=TransactionListResponse)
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


@router.get("/inbox/count", response_model=dict)
def get_inbox_count(db: Session = DB, current_user: User = CurrentUser):
    return {"count": transaction_service.get_inbox_count(db, current_user.id)}


@router.get("/{txn_id}", response_model=TransactionResponse)
def get_transaction(txn_id: int, db: Session = DB, current_user: User = CurrentUser):
    txn = transaction_service.get_by_id(db, txn_id, current_user.id)
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return txn


@router.patch("/{txn_id}", response_model=TransactionResponse)
def update_transaction(txn_id: int, data: TransactionUpdate, db: Session = DB, current_user: User = CurrentUser):
    if "category_id" in data.model_fields_set and data.category_id is not None:
        require_owned_category(db, data.category_id, current_user.id)
    txn = transaction_service.update(db, txn_id, data, current_user.id)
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
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[
                {"type": err["type"], "loc": ["body", *err["loc"]], "msg": err["msg"], "input": err["input"]}
                for err in exc.errors()
            ],
        ) from exc
    try:
        validate_auto_rule_pattern(rule_create.pattern)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=pattern_error_detail(exc)
        ) from exc
    return rule_create


@router.post("/{txn_id}/categorize", response_model=TransactionResponse)
def categorize_transaction(txn_id: int, data: TransactionCategorize, db: Session = DB, current_user: User = CurrentUser):
    require_owned_category(db, data.category_id, current_user.id)
    # The rule is validated first: an unusable pattern must leave the
    # transaction uncategorized instead of half-applying the request.
    rule_create = _auto_rule(data)
    txn = transaction_service.categorize(db, txn_id, data, current_user.id)
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    if rule_create is not None:
        rule_service.create(db, rule_create, current_user.id)
    return txn


@router.post("/bulk-categorize", response_model=dict)
def bulk_categorize(data: BulkCategorize, db: Session = DB, current_user: User = CurrentUser):
    require_owned_category(db, data.category_id, current_user.id)
    updated = transaction_service.bulk_categorize(db, data, current_user.id)
    return {"updated": updated}


@router.delete("/{txn_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_transaction(txn_id: int, db: Session = DB, current_user: User = CurrentUser):
    if not transaction_service.delete(db, txn_id, current_user.id):
        raise HTTPException(status_code=404, detail="Transaction not found.")
