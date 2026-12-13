from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, get_auth_context
from app.core.security import verify_password
from app.models.api_token import ApiToken
from app.schemas.token import TokenCreate, TokenCreatedResponse, TokenResponse, TokenUpdate
from app.services.audit_service import audit_service
from app.services.limits_service import validate_limits
from app.services.token_service import normalize_scopes, token_service

router = APIRouter()

# What a token can be granted since M2: read and the five write scopes. `propose` is a known scope
# that opens with M3; until then it is refused with PROPOSE_REFUSAL, like any scope not in this list.
AVAILABLE_SCOPES = ["read", "write:transactions", "write:rules", "write:categories", "write:budgets", "write:imports"]
PROPOSE_REFUSAL = "The propose scope is not available before milestone M3."


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _state(token: ApiToken, *keys: str) -> dict:
    """What an audit entry says about a token: the named fields, never anything secret.

    Timestamps as ISO strings (or null). Without keys: name, scopes and expires_at,
    the shape the create and revoke entries have.
    """
    fields = {
        "name": token.name,
        "scopes": token.scopes,
        "expires_at": _iso(token.expires_at),
        "paused_at": _iso(token.paused_at),
        "limits": token.limits,
    }
    return {key: fields[key] for key in keys or ("name", "scopes", "expires_at")}


def _owned_token(db: Session, token_id: int, user_id: int) -> ApiToken:
    """One of the user's own tokens. Anybody else's answers like an unknown one, so existence does not leak."""
    token = db.query(ApiToken).filter(ApiToken.id == token_id, ApiToken.user_id == user_id).first()
    if token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found.")
    return token


def _checked_limits(value: dict | None) -> dict | None:
    """The storable form of the limits a client sends. limits_service judges them; its message is the 422, like the scopes."""
    try:
        return validate_limits(value)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


def _granted_scopes(scopes: list[str]) -> list[str]:
    """Normalized scopes a token can be granted today: read and the write scopes of AVAILABLE_SCOPES.

    normalize_scopes judges the list itself (known names, read present) and its message is the 422;
    what it lets through and this milestone does not grant is `propose`, refused with PROPOSE_REFUSAL.
    Both are plain-string details, like the limits.
    """
    try:
        normalized = normalize_scopes(scopes)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if not set(normalized) <= set(AVAILABLE_SCOPES):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=PROPOSE_REFUSAL)
    return normalized


@router.post(
    "/",
    response_model=TokenCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an API token and show its secret once",
    operation_id="tokens_create",
)
def create_token(data: TokenCreate, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    if not verify_password(data.password, ctx.user.password_hash):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Wrong password.")
    scopes = _granted_scopes(data.scopes)
    # One transaction for the token and its audit entry: the service only flushes, the commit below is for both.
    token, secret = token_service.create(
        db, ctx.user.id, data.name, scopes, data.expires_in_days, limits=_checked_limits(data.limits), commit=False
    )
    audit_service.record(
        db, ctx, "token.create", "token", token.id, None, _state(token, "name", "scopes", "expires_at", "limits"),
        request.state.request_id,
    )
    db.commit()
    return TokenCreatedResponse(**TokenResponse.model_validate(token).model_dump(), token=secret)


@router.get("/", response_model=list[TokenResponse], summary="List the user's API tokens", operation_id="tokens_list")
def list_tokens(db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    return db.query(ApiToken).filter(ApiToken.user_id == ctx.user.id).order_by(ApiToken.id.desc()).all()


@router.patch(
    "/{token_id}",
    response_model=TokenResponse,
    summary="Change the name, scopes or limits of an API token",
    operation_id="tokens_update",
)
def update_token(
    token_id: int, data: TokenUpdate, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)
):
    token = _owned_token(db, token_id, ctx.user.id)
    before = _state(token, "name", "scopes", "limits")
    # Only what was sent changes: an omitted field keeps its value, a null resets the limits.
    if "name" in data.model_fields_set:
        token.name = data.name
    if "scopes" in data.model_fields_set:
        token.scopes = _granted_scopes(data.scopes)
    if "limits" in data.model_fields_set:
        token.limits = _checked_limits(data.limits)
    after = _state(token, "name", "scopes", "limits")
    if after != before:
        # One transaction for the change and its audit entry: nothing is flushed before the entry is added.
        audit_service.record(db, ctx, "token.update", "token", token.id, before, after, request.state.request_id)
        db.commit()
    return token


@router.post(
    "/{token_id}/pause",
    response_model=TokenResponse,
    summary="Pause an API token until it is resumed",
    operation_id="tokens_pause",
)
def pause_token(token_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    token = _owned_token(db, token_id, ctx.user.id)
    before = _state(token, "name", "scopes", "paused_at")
    # As with the revoke: the conditional UPDATE decides who paused, not the read
    # above, so only the request that changed the state audits, in the same
    # transaction as the change. A repeat answers 200 and writes nothing.
    paused_at = token_service.pause_if_active(db, token.id, ctx.user.id, commit=False)
    if paused_at is not None:
        after = {**before, "paused_at": paused_at.isoformat()}
        audit_service.record(db, ctx, "token.pause", "token", token.id, before, after, request.state.request_id)
        db.commit()
    return token


@router.post(
    "/{token_id}/resume",
    response_model=TokenResponse,
    summary="Resume a paused API token",
    operation_id="tokens_resume",
)
def resume_token(token_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    token = _owned_token(db, token_id, ctx.user.id)
    before = _state(token, "name", "scopes", "paused_at")
    if token_service.resume_if_paused(db, token.id, ctx.user.id, commit=False):
        after = {**before, "paused_at": None}
        audit_service.record(db, ctx, "token.resume", "token", token.id, before, after, request.state.request_id)
        db.commit()
    return token


@router.delete(
    "/{token_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke an API token",
    operation_id="tokens_revoke",
)
def revoke_token(token_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    token = _owned_token(db, token_id, ctx.user.id)
    # The conditional UPDATE decides who revoked, not the read above: a request
    # that finds the token revoked already (a second DELETE, or a concurrent one
    # that got there first) changes nothing, so there is nothing to audit either.
    before = _state(token)
    if token_service.revoke_if_active(db, token.id, ctx.user.id, commit=False):
        audit_service.record(db, ctx, "token.revoke", "token", token.id, before, None, request.state.request_id)
        db.commit()
