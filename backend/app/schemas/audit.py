from datetime import datetime

from pydantic import BaseModel, Field, StrictInt


class AuditEntryResponse(BaseModel):
    """One entry of the caller's own audit log (so no user_id: it is always the caller's)."""

    id: int
    actor: str  # "user" | "agent"
    api_token_id: int | None
    action: str  # "token.create", "transaction.categorize", ...
    resource_type: str
    resource_id: str | None
    before: dict | None
    after: dict | None
    request_id: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class UndoSinceRequest(BaseModel):
    """Undo everything from this audit entry on: a row of that id or a higher one, the unit counted as a whole."""

    # Strict on purpose (like TokenCreate.expires_in_days): the id is a whole number, and "5", 5.0 or true are
    # refused instead of being read as 5.
    audit_id: StrictInt = Field(ge=1)


class UndoResult(BaseModel):
    """What an undo did: units undone, and units skipped because they were already undone or cannot be undone
    in principle (counted in units, for one unit and for undo-since alike)."""

    undone: int
    skipped: int
