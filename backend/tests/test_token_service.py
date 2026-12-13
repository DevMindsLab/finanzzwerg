"""Migration 006 and the token service behind agent API tokens."""
import hashlib
import re
from datetime import datetime, timedelta, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import event, inspect
from sqlalchemy.exc import OperationalError

from app.database import Base, SessionLocal, engine
from app.models import ApiToken, User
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
        inspector = inspect(conn)
        assert NEW_TABLES <= set(inspector.get_table_names())
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diffs = compare_metadata(context, Base.metadata)

        # What compare_metadata does not look at: a lost UNIQUE on the hash would
        # let two tokens share a secret, a changed ON DELETE would keep tokens of
        # deleted accounts or drop audit rows with their token.
        indexes = {index["name"]: index["unique"] for index in inspector.get_indexes("api_tokens")}
        assert indexes["ix_api_tokens_token_hash"] is True
        foreign_keys = {
            (table, tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]), fk["options"].get("ondelete"))
            for table in sorted(NEW_TABLES)
            for fk in inspector.get_foreign_keys(table)
        }
        assert foreign_keys == {
            ("api_tokens", ("user_id",), "users", ("id",), "CASCADE"),
            ("audit_log", ("user_id",), "users", ("id",), "CASCADE"),
            ("audit_log", ("api_token_id",), "api_tokens", ("id",), "SET NULL"),
            # added by migration 009: the entry that undid this one
            ("audit_log", ("undone_by_entry_id",), "audit_log", ("id",), "SET NULL"),
            }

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

@pytest.fixture
def before_throttle_write():
    """Queue a hook that runs right before the throttle UPDATE reaches the database.

    That is the moment after the token lookup, so a hook can do what a concurrent
    request would do meanwhile. Cursor-level on purpose: it fires however the
    session emits the write.
    """
    hooks = []

    def intercept(conn, cursor, statement, parameters, context, executemany):
        if hooks and statement.lstrip().upper().startswith("UPDATE API_TOKENS"):
            hooks.pop(0)()

    event.listen(engine, "before_cursor_execute", intercept)
    yield hooks.append
    event.remove(engine, "before_cursor_execute", intercept)

def test_verify_survives_a_vanished_owner(db, user, before_throttle_write):
    """The owner deletes the account between the lookup and the throttle write; the row is gone by then."""
    _, secret = token_service.create(db, user.id, "cli", ["read"], None)

    def owner_leaves():
        with SessionLocal() as other:  # the DELETE /auth/me request runs on its own connection
            auth_service.delete_account(other, other.get_one(User, user.id), PASSWORD)

    before_throttle_write(owner_leaves)

    assert token_service.verify(db, secret) is None
    assert db.query(ApiToken).count() == 0

def test_verify_survives_a_failed_throttle_write(db, user, before_throttle_write):
    """The throttle write is best-effort: when it fails the token stays valid and `last_used_at` untouched."""
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)

    def connection_drops():
        raise OperationalError("UPDATE api_tokens ...", {}, RuntimeError("server closed the connection unexpectedly"))

    before_throttle_write(connection_drops)

    verified = token_service.verify(db, secret)

    assert verified is not None
    assert verified.id == token.id
    assert db.query(ApiToken.last_used_at).scalar() is None


def test_normalize_scopes_rejects_unknown_and_missing_read():
    assert normalize_scopes(["write:rules", "read", "read"]) == ["read", "write:rules"]

    with pytest.raises(ValueError, match="Unknown scopes: write:unknown"):
        normalize_scopes(["read", "write:unknown"])
    with pytest.raises(ValueError, match="'read'"):
        normalize_scopes(["write:rules"])

@pytest.mark.parametrize("scopes", [5, [1, "read"], [["read"]], [None]], ids=["int", "mixed", "nested", "none"])
def test_normalize_scopes_rejects_non_string_elements(scopes):
    """A ValueError like the other refusals, not a TypeError from set() or join()."""
    with pytest.raises(ValueError, match="list of strings"):
        normalize_scopes(scopes)

@pytest.mark.parametrize("days", [0, -5], ids=["zero", "negative"])
def test_create_refuses_an_expiry_below_one_day(db, user, days):
    """0 must not slip through as 'never expires'; None is the only way to say that."""
    with pytest.raises(ValueError, match="expires_in_days"):
        token_service.create(db, user.id, "cli", ["read"], expires_in_days=days)

    assert db.query(ApiToken).count() == 0

def test_create_keeps_none_as_never_expiring(db, user):
    token, _ = token_service.create(db, user.id, "cli", ["read"], expires_in_days=None)

    assert token.expires_at is None


def test_create_refuses_scopes_without_read(db, user):
    with pytest.raises(ValueError, match="'read'"):
        token_service.create(db, user.id, "cli", ["write:rules"], None)

    assert db.query(ApiToken).count() == 0


def test_create_stores_limits_in_the_services_form_and_refuses_the_rest(db, user):
    """Whoever calls the service, only what limits_service returns is written."""
    token, _ = token_service.create(db, user.id, "cli", ["read"], None, limits={"max_bulk": 7, "budget_max_change_abs": "10"})

    assert token.limits == {"max_bulk": 7, "budget_max_change_abs": "10.00"}
    with pytest.raises(ValueError, match="Unknown limit"):
        token_service.create(db, user.id, "cli", ["read"], None, limits={"nope": 1})

    assert db.query(ApiToken).count() == 1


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


def test_revoke_if_active_revokes_only_while_the_token_is_active(db, user):
    """The revoke is one conditional UPDATE: a second call finds nothing left to revoke."""
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)

    assert token_service.revoke_if_active(db, token.id, user.id) is True
    db.commit()
    revoked_at = db.query(ApiToken.revoked_at).filter(ApiToken.id == token.id).scalar()
    assert revoked_at is not None
    assert token_service.verify(db, secret) is None

    assert token_service.revoke_if_active(db, token.id, user.id) is False
    db.commit()
    assert db.query(ApiToken.revoked_at).filter(ApiToken.id == token.id).scalar() == revoked_at


def test_revoke_if_active_leaves_other_users_tokens_alone(db, user):
    other = auth_service.register(db, UserRegister(email="other@example.com", password=PASSWORD))
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)

    assert token_service.revoke_if_active(db, token.id, other.id) is False
    assert token_service.verify(db, secret) is not None


def test_pause_and_resume_are_conditional_updates(db, user):
    """Each changes the row once; a repeat, or somebody else's token, finds nothing left to change."""
    other = auth_service.register(db, UserRegister(email="other@example.com", password=PASSWORD))
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)
    assert token_service.pause_if_active(db, token.id, other.id) is None
    assert token_service.resume_if_paused(db, token.id, other.id) is False
    assert token_service.resume_if_paused(db, token.id, user.id) is False  # nothing paused yet

    paused_at = token_service.pause_if_active(db, token.id, user.id)

    assert paused_at is not None and paused_at.tzinfo is not None
    db.commit()
    assert db.query(ApiToken.paused_at).filter(ApiToken.id == token.id).scalar() == paused_at
    assert token_service.pause_if_active(db, token.id, user.id) is None  # a repeat finds it paused
    db.commit()
    assert db.query(ApiToken.paused_at).filter(ApiToken.id == token.id).scalar() == paused_at
    # Pausing is the owner's decision, not a verdict on the secret: verify leaves the row valid and says nothing about it.
    assert token_service.verify(db, secret) is not None

    assert token_service.resume_if_paused(db, token.id, user.id) is True
    db.commit()
    assert db.query(ApiToken.paused_at).filter(ApiToken.id == token.id).scalar() is None
    assert token_service.resume_if_paused(db, token.id, user.id) is False


def test_pausing_and_resuming_leave_a_revoked_token_alone(db, user):
    """Revoked is final: a revoked token is neither paused nor resumed, whatever state it was in when it was revoked."""
    token, _ = token_service.create(db, user.id, "cli", ["read"], None)
    token_service.revoke(db, token.id, user.id)

    assert token_service.pause_if_active(db, token.id, user.id) is None
    assert token_service.resume_if_paused(db, token.id, user.id) is False  # unpaused anyway
    db.commit()
    assert db.query(ApiToken.paused_at).filter(ApiToken.id == token.id).scalar() is None

    other, _ = token_service.create(db, user.id, "other", ["read"], None)
    assert token_service.pause_if_active(db, other.id, user.id) is not None
    token_service.revoke(db, other.id, user.id)
    db.commit()
    assert db.query(ApiToken.paused_at).filter(ApiToken.id == other.id).scalar() is not None  # paused stays paused

    assert token_service.resume_if_paused(db, other.id, user.id) is False
    db.commit()
    assert db.query(ApiToken.paused_at).filter(ApiToken.id == other.id).scalar() is not None
