from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.models.rule import MatchType
from app.schemas.category import CategoryResponse
from app.schemas.guards import reject_nulls
from app.services.regex_guard import ensure_compilable

# Which transactions the rules are applied to after a rule write or on POST /rules/apply:
# "inbox" only touches uncategorized transactions, "all" re-applies to every transaction
# except ignored ones.
ApplyMode = Literal["inbox", "all"]
# What the Integer column holds (models/rule.py): more is a 422, not a DataError (a 500).
PRIORITY_MAX = 2_147_483_647


def validate_regex_pattern(pattern: str, match_type: MatchType) -> None:
    """Raise ValueError when a regex rule's pattern does not compile or is too costly to compile.

    Only called from the sync rule service (threadpool), never from a body
    validator: the compile guard spawns a child process.
    """
    if MatchType(match_type) is not MatchType.REGEX:
        return
    ensure_compilable(pattern)


class RuleBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    pattern: str = Field(..., min_length=1, max_length=200)
    match_type: MatchType = MatchType.SUBSTRING
    category_id: int
    is_active: bool = True
    priority: int = Field(default=0, ge=0, le=PRIORITY_MAX)


class RuleCreate(RuleBase):
    # No pattern check here: FastAPI runs body validators on the event loop and
    # the compile guard spawns a child, so RuleService.create does the check in
    # the threadpool instead.
    pass


class RuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    pattern: str | None = Field(default=None, min_length=1, max_length=200)
    match_type: MatchType | None = None
    category_id: int | None = None
    is_active: bool | None = None
    priority: int | None = Field(default=None, ge=0, le=PRIORITY_MAX)

    # Nulls are rejected here; the regex check runs in the rule service against
    # the combination that is about to be stored (also when only one of pattern
    # and match_type is sent), off the event loop.
    _required_fields = reject_nulls("name", "pattern", "match_type", "category_id", "is_active", "priority")


class RuleResponse(RuleBase):
    id: int
    category: CategoryResponse
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class RuleApplyResult(BaseModel):
    """What POST /rules/apply answers: how many transactions the rules categorized."""

    categorized: int
