"""The audit log: written in the caller's transaction, readable only by the account's own sessions."""
import pytest

from app.api.deps import USER_SCOPES, AuthContext
from app.database import SessionLocal
from app.models import AuditLog
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service
from app.services.token_service import token_service
from helpers import auth

API = "/api/v1"
ENTRY_FIELDS = {
    "id",
    "actor",
    "api_token_id",
    "action",
    "resource_type",
    "resource_id",
    "before",
    "after",
    "request_id",
    "created_at",
}


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def add_entry(db, user, name: str) -> AuditLog:
    """One committed `token.create` entry written as the user would, with the name in `after`."""
    ctx = AuthContext(user=user, actor="user", token_id=None, scopes=USER_SCOPES)
    audit_service.record(db, ctx, "token.create", "token", None, None, {"name": name}, f"req-{name}")
    db.commit()
    return db.query(AuditLog).order_by(AuditLog.id.desc()).first()


def test_record_adds_the_entry_without_committing(client, make_user, db):
    """The caller's transaction decides: nothing is visible until the caller commits."""
    email, _ = make_user()
    user = auth_service.get_by_email(db, email)
    ctx = AuthContext(user=user, actor="user", token_id=None, scopes=USER_SCOPES)

    audit_service.record(db, ctx, "token.create", "token", 7, None, {"name": "cli"}, "req-12345678")

    with SessionLocal() as other:
        assert other.query(AuditLog).count() == 0
    db.commit()
    with SessionLocal() as other:
        entry = other.query(AuditLog).one()
    assert (entry.user_id, entry.actor, entry.api_token_id) == (user.id, "user", None)
    assert (entry.action, entry.resource_type, entry.resource_id) == ("token.create", "token", "7")
    assert (entry.before, entry.after, entry.request_id) == (None, {"name": "cli"}, "req-12345678")


def test_audit_lists_only_own_entries_newest_first(client, make_user, db):
    email_a, jwt_a = make_user()
    email_b, jwt_b = make_user()
    add_entry(db, auth_service.get_by_email(db, email_a), "first")
    add_entry(db, auth_service.get_by_email(db, email_b), "theirs")
    newest = add_entry(db, auth_service.get_by_email(db, email_a), "second")

    response = client.get(f"{API}/audit/", headers=auth(jwt_a))

    assert response.status_code == 200, response.text
    entries = response.json()
    assert [entry["after"]["name"] for entry in entries] == ["second", "first"]
    assert set(entries[0]) == ENTRY_FIELDS
    assert entries[0]["id"] == newest.id
    assert (entries[0]["actor"], entries[0]["api_token_id"], entries[0]["action"]) == ("user", None, "token.create")
    assert (entries[0]["resource_type"], entries[0]["resource_id"], entries[0]["before"]) == ("token", None, None)
    assert entries[0]["request_id"] == "req-second"
    # The other account sees its own entry only.
    theirs = client.get(f"{API}/audit/", headers=auth(jwt_b)).json()
    assert [entry["after"]["name"] for entry in theirs] == ["theirs"]


def test_audit_limit_is_validated(client, make_user, db):
    email, jwt = make_user()
    for name in ("one", "two", "three"):
        add_entry(db, auth_service.get_by_email(db, email), name)

    def names(limit) -> list[str]:
        response = client.get(f"{API}/audit/", headers=auth(jwt), params={"limit": limit})
        assert response.status_code == 200, response.text
        return [entry["after"]["name"] for entry in response.json()]

    assert names(2) == ["three", "two"]  # the newest ones, like every page
    assert names(500) == ["three", "two", "one"]
    for limit in (0, 501, "many"):
        response = client.get(f"{API}/audit/", headers=auth(jwt), params={"limit": limit})

        assert response.status_code == 422, response.text


def test_before_id_pages_backwards(client, make_user, db):
    email, jwt = make_user()
    one, two, three = (add_entry(db, auth_service.get_by_email(db, email), name) for name in ("one", "two", "three"))

    def page(**params) -> list[int]:
        return [entry["id"] for entry in client.get(f"{API}/audit/", headers=auth(jwt), params=params).json()]

    assert page(limit=2) == [three.id, two.id]
    assert page(limit=2, before_id=two.id) == [one.id]
    assert page(before_id=one.id) == []  # nothing older than the oldest entry
    assert page(before_id=three.id) == [two.id, one.id]


def test_agent_token_cannot_read_the_audit_log(client, make_user, db):
    email, jwt = make_user()
    user = auth_service.get_by_email(db, email)
    add_entry(db, user, "mine")
    _, secret = token_service.create(db, user.id, "agent", ["read"], None)

    response = client.get(f"{API}/audit/", headers=auth(secret))

    assert response.status_code == 403
    assert response.json()["detail"] == "Not allowed with an agent token."
    assert len(client.get(f"{API}/audit/", headers=auth(jwt)).json()) == 1
