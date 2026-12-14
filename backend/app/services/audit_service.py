"""The audit log: who did what, as a user or through which agent token.

`record` only adds the row to the caller's transaction, so a change and its
audit entry are committed together (or not at all) by the code that made the change.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog

if TYPE_CHECKING:
    from app.api.deps import AuthContext

# The imported CSV line a transaction's state carries (`agent_writes.capture_transaction`): kept in the stored row
# so that an undo recreates a deleted imported row exactly, left out of the listing unless asked for (a line of
# 100 KB is about 200 KB per entry, and a page holds up to 500).
RAW_DATA = "raw_data"


def without_raw(state: dict | None) -> dict | None:
    """A before or after state without its raw_data key; None stays None, the other keys as they are."""
    if state is None:
        return None
    return {key: value for key, value in state.items() if key != RAW_DATA}


class AuditService:
    def record(
        self,
        db: Session,
        ctx: AuthContext,
        action: str,
        resource_type: str,
        resource_id: int | str | None,
        before: dict | None,
        after: dict | None,
        request_id: str | None,
    ) -> None:
        """Add one entry for the acting context. Does not commit: the caller's transaction decides."""
        db.add(
            AuditLog(
                user_id=ctx.user.id,
                actor=ctx.actor,
                api_token_id=ctx.token_id,
                action=action,
                resource_type=resource_type,
                resource_id=str(resource_id) if resource_id is not None else None,
                before=before,
                after=after,
                request_id=request_id,
            )
        )

    def list(
        self,
        db: Session,
        user_id: int,
        limit: int,
        before_id: int | None = None,
        actor: str | None = None,
        api_token_id: int | None = None,
    ) -> list[AuditLog]:
        """The user's entries, newest first, at most `limit`; with `before_id` only the ones older than it.

        `actor` and `api_token_id` narrow that to what the user did directly or
        through one token. The user_id stays on the statement either way, so
        another user's token id simply matches nothing.
        """
        statement = select(AuditLog).where(AuditLog.user_id == user_id)
        if before_id is not None:
            statement = statement.where(AuditLog.id < before_id)
        if actor is not None:
            statement = statement.where(AuditLog.actor == actor)
        if api_token_id is not None:
            statement = statement.where(AuditLog.api_token_id == api_token_id)
        return list(db.execute(statement.order_by(AuditLog.id.desc()).limit(limit)).scalars())


audit_service = AuditService()
