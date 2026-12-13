from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.models.rule import MatchType
from app.schemas.category import CategoryResponse
from app.schemas.guards import reject_nulls
from app.services.regex_guard import ensure_compilable

# Which transactions the rules are applied to after a rule write or on POST /rules/apply:
# "inbox" only touches uncategorized transactions, "all" re-applies to every transaction
# except ignored ones.
ApplyMode = Literal["inbox", "all"]


def validate_regex_pattern(pattern: str, match_type: MatchType) -> None:
    """Raise ValueError when a regex rule's pattern does not compile or is too costly to compile."""
    if MatchType(match_type) is not MatchType.REGEX:
        return
    ensure_compilable(pattern)


def validate_auto_rule_pattern(pattern: str) -> None:
    """Raise ValueError when a pattern for an auto-created rule is not regex-ready.

    Auto rules match as substrings, but the rule editor can switch the match type
    to regex later, so the pattern must compile at creation time.
    """
    ensure_compilable(pattern)


def pattern_error_detail(exc: Exception) -> list[dict]:
    """422 detail for an unusable pattern, shaped like FastAPI's body validation errors."""
    return [{"type": "value_error", "loc": ["body"], "msg": f"Value error, {exc}"}]


class RuleBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    pattern: str = Field(..., min_length=1, max_length=200)
    match_type: MatchType = MatchType.SUBSTRING
    category_id: int
    is_active: bool = True
    priority: int = Field(default=0, ge=0)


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
    priority: int | None = Field(default=None, ge=0)

    _required_fields = reject_nulls("name", "pattern", "match_type", "category_id", "is_active", "priority")

    @model_validator(mode="after")
    def _regex_pattern_must_compile(self) -> "RuleUpdate":
        # Updates carrying only one of the two fields are checked by the rule
        # service against the values stored on the rule.
        if self.pattern is not None and self.match_type is not None:
            validate_regex_pattern(self.pattern, self.match_type)
        return self


class RuleResponse(RuleBase):
    id: int
    category: CategoryResponse
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
