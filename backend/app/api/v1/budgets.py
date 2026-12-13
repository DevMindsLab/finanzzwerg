from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, CurrentUser, get_auth_context, require_owned_category
from app.models.budget import Budget
from app.models.user import User
from app.schemas.budget import BudgetCreate, BudgetResponse, BudgetUpdate
from app.services.agent_writes import agent_token, agent_transaction, audit_rows, capture_budget
from app.services.limits_service import check_budget_change, check_daily_writes, check_delete
from app.services.budget_service import budget_service

router = APIRouter()


def _owned_budget(db: Session, budget_id: int, user_id: int) -> Budget:
    """The user's budget, or 404. An agent's request calls this inside its transaction (agent_writes): the row it
    gets is the one committed when the write is serialized, not one read before the request waited for the lock."""
    budget = budget_service.get_by_id(db, budget_id, user_id)
    if not budget:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Budget not found.")
    return budget


def _refuse_budgeted_category(db: Session, category_id: int, user_id: int) -> None:
    """A budget for this category exists already: 409.

    A user's request asks in front of its write. An agent's asks inside its transaction
    (agent_writes), right after the Idempotency-Key was claimed, so that the row it gets is
    the one committed when the write is serialized, and a retry with the key of a successful
    create reaches the key's decision — the stored 201 — before this lookup. The 409 raised
    inside the transaction rolls the claimed key row back: nothing was written, and the same
    key can be used again.
    """
    if budget_service.get_by_category(db, category_id, user_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A budget for this category already exists.")


@router.get(
    "/",
    response_model=list[BudgetResponse],
    summary="List the budgets of one month",
    operation_id="budgets_list",
)
def list_budgets(
    year: int = Query(default=None),
    month: int = Query(default=None, ge=1, le=12),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    today = date.today()
    y = year or today.year
    m = month or today.month
    return budget_service.get_all(db, y, m, current_user.id)


@router.post(
    "/",
    response_model=BudgetResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a budget",
    operation_id="budgets_create",
)
def create_budget(
    data: BudgetCreate,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if ctx.actor == "user":
        require_owned_category(db, data.category_id, ctx.user.id)
        _refuse_budgeted_category(db, data.category_id, ctx.user.id)
        budget = budget_service.create(db, data, ctx.user.id)
    else:
        with agent_transaction(db, ctx) as session:
            # Under the lock, after the Idempotency-Key was claimed (agent_writes): the category's ownership, then
            # the budget for it — a replay of this create answers the stored 201 before it gets here, and a 404 or 409
            # raised here rolls the claimed key row back, so the key can be retried.
            require_owned_category(session, data.category_id, ctx.user.id)
            _refuse_budgeted_category(session, data.category_id, ctx.user.id)
            check_budget_change(agent_token(session, ctx), None, data.amount)
            check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
            budget = budget_service.create(session, data, ctx.user.id)
            audit_rows(session, ctx, request, "budget.create", "budget", [(budget.id, None, capture_budget(budget))])
    today = date.today()
    full = budget_service.get_by_id(db, budget.id, ctx.user.id)
    spent = budget_service._spending(db, budget.category_id, today.year, today.month, ctx.user.id)
    return budget_service._to_response(full, spent)


@router.put("/{budget_id}", response_model=BudgetResponse, summary="Update a budget", operation_id="budgets_update")
def update_budget(
    budget_id: int,
    data: BudgetUpdate,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    today = date.today()
    if ctx.actor == "user":
        updated = budget_service.update(db, _owned_budget(db, budget_id, ctx.user.id), data)
    else:
        with agent_transaction(db, ctx) as session:
            budget = _owned_budget(session, budget_id, ctx.user.id)
            check_budget_change(agent_token(session, ctx), budget.amount, data.amount)
            check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
            before = capture_budget(budget)
            updated = budget_service.update(session, budget, data)
            after = capture_budget(updated)
            # Nothing changed (an unchanged amount is always allowed), so there is nothing to record.
            if after != before:
                audit_rows(session, ctx, request, "budget.update", "budget", [(budget_id, before, after)])
    spent = budget_service._spending(db, updated.category_id, today.year, today.month, ctx.user.id)
    return budget_service._to_response(updated, spent)


@router.delete(
    "/{budget_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a budget",
    operation_id="budgets_delete",
)
def delete_budget(budget_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    if ctx.actor == "user":
        budget_service.delete(db, _owned_budget(db, budget_id, ctx.user.id))
        return
    with agent_transaction(db, ctx) as session:
        budget = _owned_budget(session, budget_id, ctx.user.id)
        token = agent_token(session, ctx)
        check_delete(token)
        check_daily_writes(session, ctx.token_id, token, 1)
        before = capture_budget(budget)
        budget_service.delete(session, budget)
        audit_rows(session, ctx, request, "budget.delete", "budget", [(budget_id, before, None)])
