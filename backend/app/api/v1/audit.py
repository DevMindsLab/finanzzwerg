from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, get_auth_context
from app.schemas.audit import AuditEntryResponse, UndoResult, UndoSinceRequest
from app.services.audit_service import audit_service, without_raw
from app.services.undo_service import undo_entry, undo_since

router = APIRouter()


@router.post(
    "/undo-since",
    response_model=UndoResult,
    summary="Undo every agent request from one audit entry on, newest first",
    operation_id="audit_undo_since",
)
def undo_audit_entries_since(
    data: UndoSinceRequest,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict:
    return undo_since(db, ctx, request, data.audit_id)


@router.post(
    "/{entry_id}/undo",
    response_model=UndoResult,
    summary="Undo what one agent request did, as a whole",
    operation_id="audit_undo",
)
def undo_audit_entry(
    entry_id: int,
    request: Request,
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict:
    return undo_entry(db, ctx, request, entry_id)


@router.get(
    "/",
    response_model=list[AuditEntryResponse],
    summary="List the audit log, newest first",
    operation_id="audit_list",
)
def list_audit_entries(
    limit: int = Query(default=100, ge=1, le=500),
    before_id: int | None = Query(default=None, description="Only entries older than this entry id."),
    actor: Literal["user", "agent"] | None = Query(default=None, description="Only what the user did directly, or only what an agent token did."),
    api_token_id: int | None = Query(default=None, description="Only the entries written through this agent token."),
    include_raw: bool = Query(
        default=False,
        description="Also return each state's raw_data: the imported CSV row an entry's before or after carries "
        "(null for manual entries). Left out otherwise.",
    ),
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    entries = audit_service.list(db, ctx.user.id, limit=limit, before_id=before_id, actor=actor, api_token_id=api_token_id)
    responses = [AuditEntryResponse.model_validate(entry) for entry in entries]
    if not include_raw:
        # The stored rows stay complete (an undo restores from them); only the listing leaves the raw line out.
        for response in responses:
            response.before = without_raw(response.before)
            response.after = without_raw(response.after)
    return responses
