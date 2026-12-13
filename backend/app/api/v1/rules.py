from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.deps import DB, CurrentUser, require_owned_category
from app.models.user import User
from app.schemas.rule import ApplyMode, RuleCreate, RuleResponse, RuleUpdate
from app.services.rule_service import rule_service

router = APIRouter()

APPLY_MODE_DOC = (
    "How far the rules are applied: 'inbox' (default) only to uncategorized transactions, "
    "'all' to every transaction except ignored ones, overwriting existing categories."
)


def _apply_rules(db: Session, user_id: int, apply_mode: ApplyMode) -> int:
    if apply_mode == "all":
        return rule_service.reapply_all_rules(db, user_id)
    return rule_service.apply_rules_to_transactions(db, user_id)


@router.get("/", response_model=list[RuleResponse])
def list_rules(
    active_only: bool = Query(default=False),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    return rule_service.get_all(db, current_user.id, active_only=active_only)


@router.post("/", response_model=RuleResponse, status_code=status.HTTP_201_CREATED)
def create_rule(
    data: RuleCreate,
    apply_mode: ApplyMode = Query(default="inbox", description=APPLY_MODE_DOC),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    require_owned_category(db, data.category_id, current_user.id)
    rule = rule_service.create(db, data, current_user.id)
    _apply_rules(db, current_user.id, apply_mode)
    return rule


@router.get("/{rule_id}", response_model=RuleResponse)
def get_rule(rule_id: int, db: Session = DB, current_user: User = CurrentUser):
    rule = rule_service.get_by_id(db, rule_id, current_user.id)
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found.")
    return rule


@router.patch("/{rule_id}", response_model=RuleResponse)
def update_rule(
    rule_id: int,
    data: RuleUpdate,
    apply_mode: ApplyMode = Query(default="inbox", description=APPLY_MODE_DOC),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    if "category_id" in data.model_fields_set and data.category_id is None:
        # NOT NULL column: answer 422 instead of letting the flush fail with 500
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="category_id cannot be null.")
    if data.category_id is not None:
        require_owned_category(db, data.category_id, current_user.id)
    try:
        rule = rule_service.update(db, rule_id, data, current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found.")
    _apply_rules(db, current_user.id, apply_mode)
    return rule


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(rule_id: int, db: Session = DB, current_user: User = CurrentUser):
    if not rule_service.delete(db, rule_id, current_user.id):
        raise HTTPException(status_code=404, detail="Rule not found.")


@router.post("/apply", response_model=dict)
def apply_rules(
    apply_mode: ApplyMode = Query(default="inbox", description=APPLY_MODE_DOC),
    db: Session = DB,
    current_user: User = CurrentUser,
):
    count = _apply_rules(db, current_user.id, apply_mode)
    return {"categorized": count}
