"""Migration 006 and the token service behind agent API tokens."""
import hashlib
import re
from datetime import datetime, timedelta, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from app.database import Base, SessionLocal, engine
from app.models import ApiToken
from app.schemas.auth import UserRegister
from app.services.auth_service import auth_service
from app.services.token_service import PREFIX, normalize_scopes, token_service

NEW_TABLES = {"api_tokens", "audit_log"}
PASSWORD = "test-password-123"


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def user(db):
    return auth_service.register(db, UserRegister(email="tokens@example.com", password=PASSWORD))


def _table_names(diff) -> set[str]:
    """The tables one compare_metadata entry belongs to.

    An entry is either `(operation, schema_item)` or, for column changes, a
    list of `(operation, schema, table, column, ...)` tuples.
    """
    if isinstance(diff, list):
        return {change[2] for change in diff}
    item = diff[1]
    return {getattr(item, "table", item).name}


def test_migration_006_matches_the_models():
    """Migration 006 creates exactly what the models declare.

    `alembic check` cannot be used as-is: the older migrations already drift
    from the models (user_id columns were added nullable, budgets carries a
    leftover index), so the comparison is limited to the two new tables.
    """
    with engine.connect() as conn:
        assert NEW_TABLES <= set(inspect(conn).get_table_names())
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diffs = compare_metadata(context, Base.metadata)

    assert NEW_TABLES <= set(Base.metadata.tables)
    assert [diff for diff in diffs if _table_names(diff) & NEW_TABLES] == []


def test_verify_accepts_fresh_token(db, user):
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)

    verified = token_service.verify(db, secret)

    assert verified is not None
    assert verified.id == token.id


def test_verify_rejects_revoked(db, user):
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)
    token_service.revoke(db, token.id, user.id)

    assert token_service.verify(db, secret) is None


def test_verify_rejects_expired(db, user):
    token, secret = token_service.create(db, user.id, "cli", ["read"], expires_in_days=1)
    token.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()

    assert token_service.verify(db, secret) is None


def test_verify_rejects_unknown_secret(db, user):
    token_service.create(db, user.id, "cli", ["read"], None)

    assert token_service.verify(db, PREFIX + "0" * 40) is None


def test_hash_is_stored_not_secret(db, user):
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)
    stored = db.query(ApiToken).filter(ApiToken.id == token.id).one()

    assert stored.token_hash == hashlib.sha256(secret.encode()).hexdigest()
    assert stored.prefix == secret[:8]
    assert all(secret != getattr(stored, column.name) for column in ApiToken.__table__.columns)


def test_secret_has_the_documented_shape(db, user):
    _, secret = token_service.create(db, user.id, "cli", ["read"], None)

    assert re.fullmatch(r"fzw_[A-Za-z0-9_-]{40}", secret)


def test_last_used_at_is_refreshed_at_most_once_a_minute(db, user):
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)
    assert token.last_used_at is None

    first = token_service.verify(db, secret).last_used_at
    assert first is not None
    assert token_service.verify(db, secret).last_used_at == first

    token.last_used_at = first - timedelta(seconds=61)
    db.commit()
    assert token_service.verify(db, secret).last_used_at > first


def test_normalize_scopes_rejects_unknown_and_missing_read():
    assert normalize_scopes(["write:rules", "read", "read"]) == ["read", "write:rules"]

    with pytest.raises(ValueError, match="Unknown scopes: write:unknown"):
        normalize_scopes(["read", "write:unknown"])
    with pytest.raises(ValueError, match="'read'"):
        normalize_scopes(["write:rules"])


def test_create_refuses_scopes_without_read(db, user):
    with pytest.raises(ValueError, match="'read'"):
        token_service.create(db, user.id, "cli", ["write:rules"], None)

    assert db.query(ApiToken).count() == 0


def test_revoke_leaves_other_users_tokens_alone(db, user):
    other = auth_service.register(db, UserRegister(email="other@example.com", password=PASSWORD))
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)

    assert token_service.revoke(db, token.id, other.id) is False
    assert token_service.verify(db, secret) is not None


def test_revoke_is_idempotent(db, user):
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)
    assert token_service.revoke(db, token.id, user.id) is True
    revoked_at = token.revoked_at

    assert token_service.revoke(db, token.id, user.id) is True
    assert token.revoked_at == revoked_at
    assert token_service.verify(db, secret) is None
