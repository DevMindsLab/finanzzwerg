"""Agent API tokens.

Only the sha256 hash of a secret is stored; the secret itself is returned
exactly once by `create`. A secret starts with `fzw_`, so the auth context can
tell it apart from a session JWT.
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.api_token import ApiToken
from app.services.limits_service import validate_limits

PREFIX = "fzw_"
ALL_SCOPES = ("read", "propose", "write:transactions", "write:rules", "write:categories", "write:budgets", "write:imports")
LAST_USED_REFRESH_INTERVAL = timedelta(seconds=60)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def normalize_scopes(scopes: list[str]) -> list[str]:
    """Sorted, de-duplicated scopes; every token needs `read` and only known scopes."""
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise ValueError(f"Scopes must be a list of strings, got {scopes!r}.")
    unknown = sorted(set(scopes) - set(ALL_SCOPES))
    if unknown:
        raise ValueError(f"Unknown scopes: {', '.join(unknown)}.")
    normalized = sorted(set(scopes))
    if "read" not in normalized:
        raise ValueError("Every token needs the 'read' scope.")
    return normalized


def has_valid_scopes(value: object) -> bool:
    """Whether a stored scopes column is what `normalize_scopes` writes: a non-empty list of strings.

    Anything else got there through a direct DB write and makes the token invalid.
    """
    return isinstance(value, list) and bool(value) and all(isinstance(scope, str) for scope in value)


class TokenService:
    def create(
        self,
        db: Session,
        user_id: int,
        name: str,
        scopes: list[str],
        expires_in_days: int | None,
        limits: dict | None = None,
        commit: bool = True,
    ) -> tuple[ApiToken, str]:
        """Store a new token and return it together with its secret (the only time it exists).

        `limits` is validated here as well, so nothing but the storable form
        limits_service returns is ever written, whoever calls. With `commit=False`
        the row is only flushed: it stays in the caller's transaction, which can
        then commit it together with its audit entry.
        """
        if expires_in_days is not None and expires_in_days < 1:
            raise ValueError(f"expires_in_days must be 1 or more, got {expires_in_days} (None means never).")
        secret = PREFIX + secrets.token_urlsafe(30)
        token = ApiToken(
            user_id=user_id,
            name=name,
            token_hash=_hash(secret),
            prefix=secret[:8],
            scopes=normalize_scopes(scopes),
            expires_at=datetime.now(timezone.utc) + timedelta(days=expires_in_days) if expires_in_days else None,
            limits=validate_limits(limits),
        )
        db.add(token)
        if commit:
            db.commit()
        else:
            db.flush()  # the session does not autoflush, and refresh needs the row to exist
        db.refresh(token)
        return token, secret

    def verify(self, db: Session, secret: str) -> ApiToken | None:
        """The token behind a secret, or None when it is unknown, revoked, expired or its scopes column is tampered with.

        `last_used_at` is refreshed at most once a minute, so reads stay cheap. The
        refresh is best-effort: a failed write leaves the token valid, a row that
        is gone meanwhile (its owner deleted the account) makes it invalid.
        """
        row = db.query(ApiToken).filter(ApiToken.token_hash == _hash(secret)).first()
        if row is None or row.revoked_at is not None:
            return None
        now = datetime.now(timezone.utc)
        if row.expires_at is not None and row.expires_at <= now:
            return None
        if not has_valid_scopes(row.scopes):
            return None
        if row.last_used_at is None or now - row.last_used_at > LAST_USED_REFRESH_INTERVAL:
            return row if self._touch(db, row.id, now) else None
        return row

    def _touch(self, db: Session, token_id: int, now: datetime) -> bool:
        """Set `last_used_at` unless a concurrent request just did; False once the row is gone.

        A plain UPDATE instead of an ORM commit: nothing may fail the request
        over this bookkeeping write, so a database error is rolled back and the
        token stays valid.
        """
        statement = (
            update(ApiToken.__table__)
            .where(
                ApiToken.id == token_id,
                or_(ApiToken.last_used_at.is_(None), ApiToken.last_used_at < now - LAST_USED_REFRESH_INTERVAL),
            )
            .values(last_used_at=now)
        )
        try:
            touched = db.execute(statement).rowcount
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            return True
        if touched:
            return True
        # Not refreshed because another request was faster (the row is still
        # there) or because the row is gone (it is not).
        return db.query(ApiToken.id).filter(ApiToken.id == token_id).first() is not None

    def revoke(self, db: Session, token_id: int, user_id: int, commit: bool = True) -> bool:
        """Revoke one of the user's own tokens. False when there is no such token; a second call changes nothing.

        With `commit=False` the change stays in the caller's transaction (as with `create`).
        """
        row = db.query(ApiToken).filter(ApiToken.id == token_id, ApiToken.user_id == user_id).first()
        if row is None:
            return False
        if row.revoked_at is None:
            row.revoked_at = datetime.now(timezone.utc)
            if commit:
                db.commit()
        return True

    def revoke_if_active(self, db: Session, token_id: int, user_id: int, commit: bool = True) -> bool:
        """Revoke the token with one conditional UPDATE. True only when this call revoked it.

        Two requests can both read the token as active. The `WHERE revoked_at IS
        NULL` lets only the first UPDATE change the row; the second gets zero
        rows, so False tells it that it revoked nothing and must not audit a
        second time. False also for a token the user does not own, or one that
        was revoked before. With `commit=False` the change stays in the caller's
        transaction (as with `create`), to be committed with its audit entry.
        """
        statement = (
            update(ApiToken.__table__)
            .where(ApiToken.id == token_id, ApiToken.user_id == user_id, ApiToken.revoked_at.is_(None))
            .values(revoked_at=datetime.now(timezone.utc))
        )
        revoked = db.execute(statement).rowcount == 1
        if commit:
            db.commit()
        return revoked

    def pause_if_active(self, db: Session, token_id: int, user_id: int, commit: bool = True) -> datetime | None:
        """Pause the token with one conditional UPDATE: the `paused_at` written, or None when nothing was paused.

        Only the request whose UPDATE finds the token active and unpaused
        changes the row; a repeat, or a concurrent request that got there
        first, gets zero rows, so None tells it that it paused nothing and must
        not audit a second time. A revoked token is final: it is never paused.
        None also for a token the user does not own. With `commit=False` the
        change stays in the caller's transaction, to be committed with its
        audit entry.
        """
        paused_at = datetime.now(timezone.utc)
        statement = (
            update(ApiToken.__table__)
            .where(
                ApiToken.id == token_id,
                ApiToken.user_id == user_id,
                ApiToken.revoked_at.is_(None),
                ApiToken.paused_at.is_(None),
            )
            .values(paused_at=paused_at)
        )
        paused = db.execute(statement).rowcount == 1
        if commit:
            db.commit()
        return paused_at if paused else None

    def resume_if_paused(self, db: Session, token_id: int, user_id: int, commit: bool = True) -> bool:
        """Clear `paused_at` with one conditional UPDATE. True only when this call resumed the token.

        As with `pause_if_active`: a token that is not paused (any more), or
        one that was revoked meanwhile, gives zero rows, so False means nothing
        changed and there is nothing to audit. With `commit=False` the change
        stays in the caller's transaction.
        """
        statement = (
            update(ApiToken.__table__)
            .where(
                ApiToken.id == token_id,
                ApiToken.user_id == user_id,
                ApiToken.revoked_at.is_(None),
                ApiToken.paused_at.is_not(None),
            )
            .values(paused_at=None)
        )
        resumed = db.execute(statement).rowcount == 1
        if commit:
            db.commit()
        return resumed


token_service = TokenService()
