from datetime import datetime

from pydantic import BaseModel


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


class UndoResult(BaseModel):
    """What an undo did: units undone, and units skipped because they were already undone or cannot be undone
    in principle (counted in units, for one unit and for undo-since alike)."""

    undone: int
    skipped: int
