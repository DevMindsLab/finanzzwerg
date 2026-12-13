from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import DB, AuthContext, get_auth_context
from app.core.security import verify_password
from app.models.api_token import ApiToken
from app.schemas.token import TokenCreate, TokenCreatedResponse, TokenResponse
from app.services.audit_service import audit_service
from app.services.token_service import normalize_scopes, token_service

router = APIRouter()

# This milestone lets a token read only; the propose and write scopes open with later ones.
AVAILABLE_SCOPES = ["read"]


def _state(token: ApiToken) -> dict:
    """What an audit entry says about a token: its name, scopes and expiry, never anything secret."""
    return {
        "name": token.name,
        "scopes": token.scopes,
        "expires_at": token.expires_at.isoformat() if token.expires_at else None,
    }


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
    try:
        scopes = normalize_scopes(data.scopes)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if scopes != AVAILABLE_SCOPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Only the read scope is available so far."
        )
    # One transaction for the token and its audit entry: the service only flushes, the commit below is for both.
    token, secret = token_service.create(db, ctx.user.id, data.name, scopes, data.expires_in_days, commit=False)
    audit_service.record(db, ctx, "token.create", "token", token.id, None, _state(token), request.state.request_id)
    db.commit()
    return TokenCreatedResponse(**TokenResponse.model_validate(token).model_dump(), token=secret)


@router.get("/", response_model=list[TokenResponse], summary="List the user's API tokens", operation_id="tokens_list")
def list_tokens(db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    return db.query(ApiToken).filter(ApiToken.user_id == ctx.user.id).order_by(ApiToken.id.desc()).all()


@router.delete(
    "/{token_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke an API token",
    operation_id="tokens_revoke",
)
def revoke_token(token_id: int, request: Request, db: Session = DB, ctx: AuthContext = Depends(get_auth_context)):
    token = db.query(ApiToken).filter(ApiToken.id == token_id, ApiToken.user_id == ctx.user.id).first()
    if token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found.")
    # The conditional UPDATE decides who revoked, not the read above: a request
    # that finds the token revoked already (a second DELETE, or a concurrent one
    # that got there first) changes nothing, so there is nothing to audit either.
    before = _state(token)
    if token_service.revoke_if_active(db, token.id, ctx.user.id, commit=False):
        audit_service.record(db, ctx, "token.revoke", "token", token.id, before, None, request.state.request_id)
        db.commit()
