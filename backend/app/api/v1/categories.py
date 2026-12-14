from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, CurrentUser, get_auth_context
from app.models.category import Category
from app.models.user import User
from app.schemas.category import CategoryCreate, CategoryResponse, CategoryUpdate
from app.services.agent_writes import (
    agent_token,
    agent_transaction,
    audit_rows,
    capture_budget,
    capture_category,
    capture_rule,
    capture_transaction,
)
from app.services.budget_service import budget_service
from app.services.limits_service import check_daily_writes, check_delete
from app.services.category_service import category_service
from app.services.rule_service import rule_service
from app.services.transaction_service import transaction_service

router = APIRouter()


def _deletable_category(db: Session, category_id: int, user_id: int, *, lock: bool = False) -> Category:
    """The user's category if it can be deleted at all: 404 when there is none, 400 for a default one. An agent's
    request calls this inside its transaction (agent_writes), with `lock`: category_service.lock_tree has taken the
    data locks first (lock_order.py) — the tree's transactions, rules, budget, then the category — so the row it
    returns, and the before-states the delete route captures right after, are the ones committed when the write was
    serialized, not ones read before the request waited for a user's write that held one of those rows."""
    cat = category_service.lock_tree(db, category_id, user_id) if lock else category_service.get_by_id(db, category_id, user_id)
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    if cat.is_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Default categories cannot be deleted.",
        )
    return cat


def _refuse_taken_name(db: Session, name: str, user_id: int, *, own_id: int | None = None) -> None:
    """Another of the user's categories carries the name already: 409. `own_id` is the category that is being
    renamed: its own name is no other's.

    A user's request asks in front of its write. An agent's asks inside its transaction
    (agent_writes), right after the Idempotency-Key was claimed, so that the row it gets is
    the one committed when the write is serialized, and a retry with the key of a successful
    create or rename reaches the key's decision — the stored 201 or 200 — before this lookup.
    The 409 raised inside the transaction rolls the claimed key row back: nothing was written,
    and the same key can be used again. Two renames to one name are decided one after the other
    there too: the second finds the first's row, not the database's unique constraint.
    """
    existing = category_service.get_by_name(db, name, user_id)
    if existing is not None and existing.id != own_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Category '{name}' already exists.")


@router.get(
    "/",
    response_model=list[CategoryResponse],
    summary="List the user's categories",
    operation_id="categories_list",
)
def list_categories(db: Session = DB, current_user: User = CurrentUser):
    categories = category_service.get_all(db, current_user.id)
    result = []
    for cat in categories:
        response = CategoryResponse.model_validate(cat)
        response.transaction_count = category_service.get_transaction_count(db, cat.id, current_user.id)
        result.append(response)
    return result


@router.post(
    "/",
    response_model=CategoryResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a category",
    operation_id="categories_create",
)
def create_category(
    data: CategoryCreate,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if ctx.actor == "user":
        _refuse_taken_name(db, data.name, ctx.user.id)
        return category_service.create(db, data, ctx.user.id)
    with agent_transaction(db, ctx) as session:
        # Under the lock, after the Idempotency-Key was claimed (agent_writes): a replay of this create answers the
        # stored 201 before it gets here, and the 409 raised here rolls the claimed key row back, so the key can be retried.
        _refuse_taken_name(session, data.name, ctx.user.id)
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
        cat = category_service.create(session, data, ctx.user.id)
        audit_rows(session, ctx, request, "category.create", "category", [(cat.id, None, capture_category(cat))])
    return cat


@router.get(
    "/{category_id}",
    response_model=CategoryResponse,
    summary="Get one category",
    operation_id="categories_get",
)
def get_category(category_id: int, db: Session = DB, current_user: User = CurrentUser):
    cat = category_service.get_by_id(db, category_id, current_user.id)
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    response = CategoryResponse.model_validate(cat)
    response.transaction_count = category_service.get_transaction_count(db, cat.id, current_user.id)
    return response


@router.patch(
    "/{category_id}",
    response_model=CategoryResponse,
    summary="Update a category",
    operation_id="categories_update",
)
def update_category(
    category_id: int,
    data: CategoryUpdate,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if ctx.actor == "user":
        if data.name:
            _refuse_taken_name(db, data.name, ctx.user.id, own_id=category_id)
        cat = category_service.update(db, category_id, data, ctx.user.id)
    else:
        with agent_transaction(db, ctx) as session:
            # Under the lock, after the Idempotency-Key was claimed (agent_writes): a replay of this rename answers the
            # stored 200 before it gets here, and the 409 raised here rolls the claimed key row back, so the key can
            # be retried. The name comes before the row, as on the user's path: 409, then 404.
            if data.name:
                _refuse_taken_name(session, data.name, ctx.user.id, own_id=category_id)
            cat = category_service.get_by_id(session, category_id, ctx.user.id)
            if cat is not None:
                check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1)
                before = capture_category(cat)
                cat = category_service.update(session, category_id, data, ctx.user.id)
                after = capture_category(cat)
                # Nothing changed, so there is nothing to record.
                if after != before:
                    audit_rows(session, ctx, request, "category.update", "category", [(category_id, before, after)])
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    return cat


@router.delete(
    "/{category_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a category",
    operation_id="categories_delete",
)
def delete_category(category_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    if ctx.actor == "user":
        _deletable_category(db, category_id, ctx.user.id)
        category_service.delete(db, category_id, ctx.user.id)
        return
    # The delete reaches further than the category: its transactions go back to
    # the inbox, and the database removes its rules and its budget. Each of those
    # rows gets its own entry, next to the category's, so an undo can restore them.
    with agent_transaction(db, ctx) as session:
        # The locks first (lock_tree, lock_order.py), then the captures: read as they were locked, a user's write
        # that held one of these rows has landed by now — a before-state from in front of the locks would be stale,
        # and the undo would write it back over that write.
        cat = _deletable_category(session, category_id, ctx.user.id, lock=True)
        token = agent_token(session, ctx)
        check_delete(token)
        before = capture_category(cat)
        unlinked = [(t.id, capture_transaction(t)) for t in category_service.get_transactions(session, category_id, ctx.user.id)]
        removed = [(r.id, capture_rule(r)) for r in rule_service.get_by_category(session, category_id, ctx.user.id)]
        budget = budget_service.get_by_category(session, category_id, ctx.user.id)
        removed_budgets = [(budget.id, capture_budget(budget))] if budget is not None else []
        check_daily_writes(session, ctx.token_id, token, 1 + len(unlinked) + len(removed) + len(removed_budgets))
        # The tree has been locked since _deletable_category, so nothing of it changes until the commit; the service
        # is told so and does not lock again. A delete that deleted nothing remains the 404 of a missing row and
        # writes no entry (the transaction rolls back). It locks every row the delete reaches first, in the lock
        # order (lock_order.py), then writes — the user's path, which calls it without the flag.
        if not category_service.delete(session, category_id, ctx.user.id, locked=True):
            raise HTTPException(status_code=404, detail="Category not found.")
        # The service's bulk UPDATE bypasses the identity map: expire and read the rows fresh.
        session.expire_all()
        after = {t.id: capture_transaction(t) for t in transaction_service.get_by_ids(session, [i for i, _ in unlinked], ctx.user.id)}
        audit_rows(session, ctx, request, "category.delete", "category", [(category_id, before, None)])
        audit_rows(session, ctx, request, "transaction.update", "transaction", [(i, b, after[i]) for i, b in unlinked])
        audit_rows(session, ctx, request, "rule.delete", "rule", [(i, b, None) for i, b in removed])
        audit_rows(session, ctx, request, "budget.delete", "budget", [(i, b, None) for i, b in removed_budgets])
