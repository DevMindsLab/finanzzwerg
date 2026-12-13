from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, CurrentUser, get_auth_context, require_owned_category
from app.models.user import User
from app.schemas.rule import ApplyMode, RuleApplyResult, RuleCreate, RuleResponse, RuleUpdate
from app.services.agent_writes import RuleApplyAudit, agent_token, agent_transaction, audit_rows, capture_rule
from app.services.limits_service import check_daily_writes, check_delete
from app.services.rule_service import rule_service

router = APIRouter()

APPLY_MODE_DOC = (
    "How far the rules are applied: 'inbox' (default) only to uncategorized transactions, "
    "'all' to every transaction except ignored ones, overwriting existing categories."
)


def _apply_rules(
    db: Session, user_id: int, apply_mode: ApplyMode, before_change: RuleApplyAudit | None = None, *, targets_locked: bool = False
) -> int:
    """The engine's apply; `targets_locked` when the caller locked its targets before it touched a rule."""
    if apply_mode == "all":
        return rule_service.reapply_all_rules(db, user_id, before_change=before_change, targets_locked=targets_locked)
    return rule_service.apply_rules_to_transactions(db, user_id, before_change=before_change, targets_locked=targets_locked)


@router.get("/", response_model=list[RuleResponse], summary="List the user's rules", operation_id="rules_list")
def list_rules(
    active_only: bool = Query(default=False),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    return rule_service.get_all(db, current_user.id, active_only=active_only)


@router.post(
    "/",
    response_model=RuleResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a rule",
    operation_id="rules_create",
)
def create_rule(
    data: RuleCreate,
    request: Request,
    apply_mode: ApplyMode = Query(default="inbox", description=APPLY_MODE_DOC),
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    require_owned_category(db, data.category_id, ctx.user.id)
    if ctx.actor == "user":
        try:
            rule = rule_service.create(db, data, ctx.user.id)
        except ValueError as exc:
            raise _unusable_pattern(exc)
        _apply_rules(db, ctx.user.id, apply_mode)
        return rule
    # Agents: the rule, the transactions the apply changes and their audit rows are one transaction.
    with agent_transaction(db, ctx) as session:
        # The lock order (lock_order.py): the transactions the apply may change are locked before the rule is
        # inserted — its category gets the database's key-share lock — and the apply changes them.
        rule_service.lock_apply_targets(session, ctx.user.id, inbox_only=apply_mode == "inbox")
        try:
            rule = rule_service.create(session, data, ctx.user.id)
        except ValueError as exc:
            raise _unusable_pattern(exc)
        applied = RuleApplyAudit()
        _apply_rules(session, ctx.user.id, apply_mode, before_change=applied, targets_locked=True)
        # How far the apply reaches is known only now; still inside the transaction, before the commit.
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), 1 + len(applied.changes))
        audit_rows(session, ctx, request, "rule.create", "rule", [(rule.id, None, capture_rule(rule))])
        audit_rows(session, ctx, request, "transaction.categorize", "transaction", applied.rows())
    return rule


def _unusable_pattern(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


@router.get("/{rule_id}", response_model=RuleResponse, summary="Get one rule", operation_id="rules_get")
def get_rule(rule_id: int, db: Session = DB, current_user: User = CurrentUser):
    rule = rule_service.get_by_id(db, rule_id, current_user.id)
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found.")
    return rule


@router.patch("/{rule_id}", response_model=RuleResponse, summary="Update a rule", operation_id="rules_update")
def update_rule(
    rule_id: int,
    data: RuleUpdate,
    request: Request,
    apply_mode: ApplyMode = Query(default="inbox", description=APPLY_MODE_DOC),
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if "category_id" in data.model_fields_set and data.category_id is not None:
        require_owned_category(db, data.category_id, ctx.user.id)
    if ctx.actor == "user":
        try:
            rule = rule_service.update(db, rule_id, data, ctx.user.id)
        except ValueError as exc:
            raise _unusable_pattern(exc)
        if not rule:
            raise HTTPException(status_code=404, detail="Rule not found.")
        _apply_rules(db, ctx.user.id, apply_mode)
        return rule
    with agent_transaction(db, ctx) as session:
        # The lock order (lock_order.py): the transactions the apply may change are locked before the rule row
        # is — the update of the rule and the apply took them the other way round, against an undo.
        rule_service.lock_apply_targets(session, ctx.user.id, inbox_only=apply_mode == "inbox")
        rule = rule_service.get_by_id(session, rule_id, ctx.user.id)
        if not rule:
            raise HTTPException(status_code=404, detail="Rule not found.")
        before = capture_rule(rule)
        try:
            rule = rule_service.update(session, rule_id, data, ctx.user.id)
        except ValueError as exc:
            raise _unusable_pattern(exc)
        after = capture_rule(rule)
        # An unchanged rule has no row of its own; what its re-apply changes still does.
        rule_rows = [(rule_id, before, after)] if after != before else []
        applied = RuleApplyAudit()
        _apply_rules(session, ctx.user.id, apply_mode, before_change=applied, targets_locked=True)
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), len(rule_rows) + len(applied.changes))
        audit_rows(session, ctx, request, "rule.update", "rule", rule_rows)
        audit_rows(session, ctx, request, "transaction.categorize", "transaction", applied.rows())
    return rule


@router.delete(
    "/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a rule",
    operation_id="rules_delete",
)
def delete_rule(rule_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    if ctx.actor == "user":
        deleted = rule_service.delete(db, rule_id, ctx.user.id)
    else:
        with agent_transaction(db, ctx) as session:
            rule = rule_service.get_by_id(session, rule_id, ctx.user.id)
            deleted = rule is not None
            if deleted:
                token = agent_token(session, ctx)
                check_delete(token)
                check_daily_writes(session, ctx.token_id, token, 1)
                before = capture_rule(rule)
                rule_service.delete(session, rule_id, ctx.user.id)
                audit_rows(session, ctx, request, "rule.delete", "rule", [(rule_id, before, None)])
    if not deleted:
        raise HTTPException(status_code=404, detail="Rule not found.")


@router.post(
    "/apply",
    response_model=RuleApplyResult,
    summary="Apply the active rules to existing transactions",
    operation_id="rules_apply",
)
def apply_rules(
    request: Request,
    apply_mode: ApplyMode = Query(default="inbox", description=APPLY_MODE_DOC),
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    if ctx.actor == "user":
        return {"categorized": _apply_rules(db, ctx.user.id, apply_mode)}
    with agent_transaction(db, ctx) as session:
        applied = RuleApplyAudit()
        count = _apply_rules(session, ctx.user.id, apply_mode, before_change=applied)
        check_daily_writes(session, ctx.token_id, agent_token(session, ctx), len(applied.changes))
        audit_rows(session, ctx, request, "transaction.categorize", "transaction", applied.rows())
    return {"categorized": count}
