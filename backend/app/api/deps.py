from collections.abc import Generator
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError

from app.api.errors import ApiError
from app.core.security import decode_access_token
from app.database import SessionLocal
from app.models.user import User
from app.services.auth_service import auth_service
from app.services.category_service import category_service
from app.services.idempotency_service import IdempotencyClaim, idempotency_service
from app.services.rate_limit_service import rate_limiter
from app.services.token_service import ALL_SCOPES, PREFIX, has_valid_scopes, token_service

_bearer = HTTPBearer(auto_error=False)
USER_SCOPES = frozenset(ALL_SCOPES)


@dataclass(frozen=True)
class AuthContext:
    """Who is acting: a user session or an agent token, and with which scopes."""

    user: User
    actor: str  # "user" | "agent"
    token_id: int | None
    scopes: frozenset[str]
    # The Idempotency-Key of an agent's write that carried one (None everywhere else); the transaction that
    # claims the key row marks on it that this request owns the row (idempotency_service.IdempotencyClaim).
    idempotency: IdempotencyClaim | None = None

    def has(self, scope: str) -> bool:
        return scope in self.scopes


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def require_owned_category(db: Session, category_id: int, user_id: int) -> None:
    """Guard for requests that embed a category_id.

    A category of another user answers exactly like a missing one (404), so the
    check neither leaks existence nor lets foreign references into rules,
    budgets or transactions.
    """
    if not category_service.get_by_id(db, category_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found.")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"})


def get_auth_context(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> AuthContext:
    """Resolve the bearer credential: `fzw_…` is an agent token, anything else the session JWT.

    The stored scopes count only as a list of strings; anything else (a direct DB
    write) is an invalid token, never a 500 or access. So is a token row that is
    gone by the time it is read: its owner deleted the account on another
    connection in the instant after the throttle write. A paused token is valid
    but out of service: it answers 401 `Token is paused.` until resumed.

    An agent token that passed all of that counts against its rate limit: above
    it the request answers 429 with `Retry-After`. Nothing that failed on the
    way here counts, and a user session never does.

    An `Idempotency-Key` is judged only for an agent and only for a write that
    carries one (the middleware in app.main hashed the request and left the key
    on `request.state`): its value answers 422 `invalid_idempotency_key`, a
    valid one travels on the context to the write's transaction. A user
    session's header is ignored entirely, as is one on a read.
    """
    if credentials is None:
        raise _unauthorized("Not authenticated.")
    secret = credentials.credentials
    if secret.startswith(PREFIX):
        row = token_service.verify(db, secret)
        try:
            scopes = None if row is None else row.scopes
            paused = row is not None and row.paused_at is not None
        except ObjectDeletedError as exc:
            raise _unauthorized("Invalid or revoked token.") from exc
        if scopes is None or not has_valid_scopes(scopes):
            raise _unauthorized("Invalid or revoked token.")
        if paused:
            raise _unauthorized("Token is paused.")
        user = auth_service.get_by_id(db, row.user_id)
        if not user or not user.is_active:
            raise _unauthorized("User not found or inactive.")
        retry_after = rate_limiter.check(row.id)
        if retry_after is not None:
            raise ApiError(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "rate_limited",
                "Rate limit exceeded.",
                headers={"Retry-After": str(retry_after)},
            )
        key = getattr(request.state, "idempotency_key", None)  # set by IdempotencyMiddleware, for a write with the header
        claim = None if key is None else idempotency_service.for_request(key, request.state.idempotency_hash)
        ctx = AuthContext(
            user=user, actor="agent", token_id=row.id, scopes=frozenset(scopes), idempotency=claim
        )
    else:
        user_id = decode_access_token(secret)
        if user_id is None:
            raise _unauthorized("Invalid or expired token.")
        user = auth_service.get_by_id(db, user_id)
        if not user or not user.is_active:
            raise _unauthorized("User not found or inactive.")
        ctx = AuthContext(user=user, actor="user", token_id=None, scopes=USER_SCOPES)
    request.state.auth = ctx
    return ctx


def get_current_user(ctx: AuthContext = Depends(get_auth_context)) -> User:
    return ctx.user


# Convenience dependency annotations
DB = Depends(get_db)
CurrentUser = Depends(get_current_user)
