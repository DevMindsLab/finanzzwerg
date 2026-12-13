from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, get_auth_context
from app.schemas.audit import AuditEntryResponse
from app.services.audit_service import audit_service

router = APIRouter()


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
    db: Session = DB,
    ctx: AuthContext = Depends(get_auth_context),
):
    return audit_service.list(db, ctx.user.id, limit=limit, before_id=before_id, actor=actor, api_token_id=api_token_id)
