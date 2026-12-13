"""Agent API tokens.

Only the sha256 hash of a secret is stored; the secret itself is returned
exactly once by `create`. A secret starts with `fzw_`, so the auth context can
tell it apart from a session JWT.
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.api_token import ApiToken

PREFIX = "fzw_"
ALL_SCOPES = ("read", "propose", "write:transactions", "write:rules", "write:categories", "write:budgets", "write:imports")
LAST_USED_REFRESH_INTERVAL = timedelta(seconds=60)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def normalize_scopes(scopes: list[str]) -> list[str]:
    """Sorted, de-duplicated scopes; every token needs `read` and only known scopes."""
    unknown = sorted(set(scopes) - set(ALL_SCOPES))
    if unknown:
        raise ValueError(f"Unknown scopes: {', '.join(unknown)}.")
    normalized = sorted(set(scopes))
    if "read" not in normalized:
        raise ValueError("Every token needs the 'read' scope.")
    return normalized


class TokenService:
    def create(
        self, db: Session, user_id: int, name: str, scopes: list[str], expires_in_days: int | None
    ) -> tuple[ApiToken, str]:
        """Store a new token and return it together with its secret (the only time it exists)."""
        secret = PREFIX + secrets.token_urlsafe(30)
        token = ApiToken(
            user_id=user_id,
            name=name,
            token_hash=_hash(secret),
            prefix=secret[:8],
            scopes=normalize_scopes(scopes),
            expires_at=datetime.now(timezone.utc) + timedelta(days=expires_in_days) if expires_in_days else None,
        )
        db.add(token)
        db.commit()
        db.refresh(token)
        return token, secret

    def verify(self, db: Session, secret: str) -> ApiToken | None:
        """The token behind a secret, or None when it is unknown, revoked or expired.

        `last_used_at` is refreshed at most once a minute, so reads stay cheap.
        """
        row = db.query(ApiToken).filter(ApiToken.token_hash == _hash(secret)).first()
        if row is None or row.revoked_at is not None:
            return None
        now = datetime.now(timezone.utc)
        if row.expires_at is not None and row.expires_at <= now:
            return None
        if row.last_used_at is None or now - row.last_used_at > LAST_USED_REFRESH_INTERVAL:
            row.last_used_at = now
            db.commit()
        return row

    def revoke(self, db: Session, token_id: int, user_id: int) -> bool:
        """Revoke one of the user's own tokens. False when there is no such token; a second call changes nothing."""
        row = db.query(ApiToken).filter(ApiToken.id == token_id, ApiToken.user_id == user_id).first()
        if row is None:
            return False
        if row.revoked_at is None:
            row.revoked_at = datetime.now(timezone.utc)
            db.commit()
        return True


token_service = TokenService()
