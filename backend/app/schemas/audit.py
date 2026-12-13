from datetime import datetime

from pydantic import BaseModel, Field, StrictInt, model_validator

from app.services.undo_service import entry_undoable


class AuditEntryResponse(BaseModel):
    """One entry of the caller's own audit log (so no user_id: it is always the caller's).

    undone says the entry's unit was undone; undoable that the entry belongs to an agent unit that can be
    undone in principle (it stays true once the unit was undone). Both come from the loaded columns alone:
    an agent row of an action that has an inverse, and undone_at being set.
    """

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
    undone: bool
    undoable: bool

    model_config = {"from_attributes": True}

    @model_validator(mode="before")
    @classmethod
    def _from_the_row(cls, value):
        # The two booleans are not columns: judged from the entry the listing loaded, with no further query.
        if hasattr(value, "undone_at") and hasattr(value, "action"):
            state = {name: getattr(value, name) for name in ("id", "actor", "api_token_id", "action", "resource_type", "resource_id", "before", "after", "request_id", "created_at")}
            return {**state, "undone": value.undone_at is not None, "undoable": entry_undoable(value)}
        return value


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
