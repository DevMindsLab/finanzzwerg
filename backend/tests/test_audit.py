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
    "undone",
    "undoable",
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


def add_agent_entry(db, user, token_id: int, name: str) -> AuditLog:
    """One committed entry written through an agent token, with the name in `after`."""
    ctx = AuthContext(user=user, actor="agent", token_id=token_id, scopes=frozenset({"read"}))
    audit_service.record(db, ctx, "transaction.categorize", "transaction", 1, None, {"name": name}, f"req-{name}")
    db.commit()
    return db.query(AuditLog).order_by(AuditLog.id.desc()).first()


def page(client, jwt, **params) -> list[dict]:
    response = client.get(f"{API}/audit/", headers=auth(jwt), params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_audit_filters_by_actor(client, make_user, db):
    email, jwt = make_user()
    user = auth_service.get_by_email(db, email)
    token_id = token_service.create(db, user.id, "agent", ["read"], None)[0].id
    add_entry(db, user, "user one")
    add_agent_entry(db, user, token_id, "agent one")
    add_entry(db, user, "user two")
    add_agent_entry(db, user, token_id, "agent two")

    users = page(client, jwt, actor="user")
    agents = page(client, jwt, actor="agent")

    assert [entry["after"]["name"] for entry in users] == ["user two", "user one"]
    assert [(entry["after"]["name"], entry["api_token_id"]) for entry in agents] == [("agent two", token_id), ("agent one", token_id)]
    assert [entry["after"]["name"] for entry in page(client, jwt)] == ["agent two", "user two", "agent one", "user one"]


@pytest.mark.parametrize("actor", ["users", "User", "system", ""], ids=["plural", "capitalised", "unknown", "empty"])
def test_audit_refuses_an_actor_other_than_user_or_agent(client, make_user, actor):
    _, jwt = make_user()

    response = client.get(f"{API}/audit/", headers=auth(jwt), params={"actor": actor})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["query", "actor"]


def test_audit_filters_by_token_and_answers_empty_for_foreign_or_unknown_tokens(client, make_user, db):
    email_a, jwt_a = make_user()
    email_b, jwt_b = make_user()
    user_a = auth_service.get_by_email(db, email_a)
    user_b = auth_service.get_by_email(db, email_b)
    first, _ = token_service.create(db, user_a.id, "first", ["read"], None)
    second, _ = token_service.create(db, user_a.id, "second", ["read"], None)
    theirs, _ = token_service.create(db, user_b.id, "theirs", ["read"], None)
    add_agent_entry(db, user_a, first.id, "first one")
    add_agent_entry(db, user_b, theirs.id, "theirs")
    add_agent_entry(db, user_a, second.id, "second one")
    add_agent_entry(db, user_a, first.id, "first two")
    add_entry(db, user_a, "user")

    own_first = page(client, jwt_a, api_token_id=first.id)
    own_second = page(client, jwt_a, api_token_id=second.id)

    assert [entry["after"]["name"] for entry in own_first] == ["first two", "first one"]
    assert {(entry["actor"], entry["api_token_id"]) for entry in own_first} == {("agent", first.id)}
    assert [entry["after"]["name"] for entry in own_second] == ["second one"]
    # Somebody else's token answers like one that does not exist: nothing, and no hint.
    assert page(client, jwt_a, api_token_id=theirs.id) == []
    assert page(client, jwt_a, api_token_id=999999) == []
    assert [entry["after"]["name"] for entry in page(client, jwt_b, api_token_id=theirs.id)] == ["theirs"]


def test_audit_filters_combine_with_limit_and_before_id(client, make_user, db):
    email, jwt = make_user()
    user = auth_service.get_by_email(db, email)
    first, _ = token_service.create(db, user.id, "first", ["read"], None)
    second, _ = token_service.create(db, user.id, "second", ["read"], None)
    a1 = add_agent_entry(db, user, first.id, "first one")
    u1 = add_entry(db, user, "user one")
    a2 = add_agent_entry(db, user, first.id, "first two")
    add_agent_entry(db, user, second.id, "second one")
    u2 = add_entry(db, user, "user two")
    a3 = add_agent_entry(db, user, first.id, "first three")

    newest_first = page(client, jwt, actor="agent", api_token_id=first.id)

    assert [entry["id"] for entry in newest_first] == [a3.id, a2.id, a1.id]
    assert [entry["id"] for entry in page(client, jwt, actor="agent", api_token_id=first.id, limit=2)] == [a3.id, a2.id]
    older = page(client, jwt, actor="agent", api_token_id=first.id, limit=2, before_id=a2.id)
    assert [entry["id"] for entry in older] == [a1.id]
    assert page(client, jwt, actor="agent", api_token_id=first.id, before_id=a1.id) == []
    assert [entry["id"] for entry in page(client, jwt, actor="user", before_id=a3.id)] == [u2.id, u1.id]
    assert page(client, jwt, actor="user", api_token_id=first.id) == []  # a user entry has no token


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
