from datetime import date
from typing import Literal

from fastapi import APIRouter, Query
from sqlalchemy.orm import Session

from app.api.deps import DB, CurrentUser
from app.models.user import User
from app.schemas.analytics import RecurringPayment, SpendingEntry
from app.services.analytics_service import analytics_service

router = APIRouter()


@router.get(
    "/spending",
    response_model=list[SpendingEntry],
    summary="Group the spending by category, month or description",
    operation_id="analytics_spending",
)
def get_spending(
    group_by: Literal["category", "month", "description"] = Query(default="category"),
    date_from: date = Query(default=None),
    date_to: date = Query(default=None),
    transaction_type: Literal["income", "expense"] | None = Query(default=None),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    return analytics_service.get_spending(
        db,
        current_user.id,
        group_by=group_by,
        date_from=date_from,
        date_to=date_to,
        transaction_type=transaction_type,
    )


@router.get(
    "/recurring",
    response_model=list[RecurringPayment],
    summary="Find recurring payments",
    operation_id="analytics_recurring",
)
def get_recurring(
    months: int = Query(default=6, ge=1, le=120),
    min_occurrences: int = Query(default=3, ge=2, le=60),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    return analytics_service.get_recurring(
        db, current_user.id, months=months, min_occurrences=min_occurrences
    )
