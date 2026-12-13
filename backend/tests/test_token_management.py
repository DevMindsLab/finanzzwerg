"""Token management: the owner's tokens, the secret shown exactly once, every change audited."""
import hashlib
import re
from datetime import datetime

import pytest
from sqlalchemy import event

from app.api.deps import USER_SCOPES, AuthContext
from app.api.v1.tokens import AVAILABLE_SCOPES
from app.database import SessionLocal, engine
from app.models import ApiToken, AuditLog, User
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service
from app.services.token_service import ALL_SCOPES, token_service
from helpers import auth, create_category

API = "/api/v1"
PASSWORD = "test-password-123"  # what conftest's make_user registers with
PROPOSE_REFUSAL = "The propose scope is not available before milestone M3."
TOKEN_FIELDS = {
    "id", "name", "prefix", "scopes", "created_at", "last_used_at", "expires_at", "revoked_at", "paused_at",
    "limits", "effective_limits",
}
EVERY_WRITE_SCOPE = [
    "read",
    "write:transactions",
    "write:rules",
    "write:categories",
    "write:budgets",
    "write:imports",
]
EVERY_SCOPE = EVERY_WRITE_SCOPE[:1] + ["propose"] + EVERY_WRITE_SCOPE[1:]


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def before_revoke_write():
    """Queue a hook that runs right before the first UPDATE of api_tokens reaches the database.

    That is the moment after the route has read the token row, so a hook can do
    what a concurrent request does meanwhile, on its own connection.
    """
    hooks = []

    def intercept(conn, cursor, statement, parameters, context, executemany):
        if hooks and statement.lstrip().upper().startswith("UPDATE API_TOKENS"):
            hooks.pop(0)()

    event.listen(engine, "before_cursor_execute", intercept)
    yield hooks.append
    event.remove(engine, "before_cursor_execute", intercept)


def payload(**overrides) -> dict:
    return {"name": "cli", "scopes": ["read"], "expires_in_days": None, "password": PASSWORD, **overrides}


def create(client, jwt, headers=None, **overrides):
    return client.post(f"{API}/tokens/", headers={**auth(jwt), **(headers or {})}, json=payload(**overrides))


def tokens(client, jwt) -> list[dict]:
    response = client.get(f"{API}/tokens/", headers=auth(jwt))
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "body",
    [payload(password=None), {key: value for key, value in payload().items() if key != "password"}],
    ids=["null", "missing"],
)
def test_create_requires_password(client, make_user, db, body):
    _, jwt = make_user()

    response = client.post(f"{API}/tokens/", headers=auth(jwt), json=body)

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "password"]
    assert db.query(ApiToken).count() == 0


def test_create_with_wrong_password_is_400_and_writes_nothing(client, make_user, db):
    _, jwt = make_user()

    response = create(client, jwt, password="not-the-password")

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Wrong password."
    assert db.query(ApiToken).count() == 0
    assert db.query(AuditLog).count() == 0


def test_secret_is_returned_once_and_never_stored(client, make_user, db):
    _, jwt = make_user()

    response = create(client, jwt)

    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == TOKEN_FIELDS | {"token"}
    secret = body["token"]
    assert re.fullmatch(r"fzw_[A-Za-z0-9_-]{40}", secret)
    assert body["prefix"] == secret[:8]
    stored = db.query(ApiToken).one()
    assert stored.token_hash == hashlib.sha256(secret.encode()).hexdigest()
    assert all(secret != getattr(stored, column.name) for column in ApiToken.__table__.columns)

    listing = client.get(f"{API}/tokens/", headers=auth(jwt))

    assert listing.status_code == 200, listing.text
    assert secret not in listing.text
    assert stored.token_hash not in listing.text
    assert [set(token) for token in listing.json()] == [TOKEN_FIELDS]


def test_list_hides_secret_and_foreign_tokens(client, make_user):
    _, jwt = make_user()
    _, stranger = make_user()
    mine = [create(client, jwt, name="one").json()["id"], create(client, jwt, name="two").json()["id"]]
    theirs = create(client, stranger, name="theirs").json()

    listed = tokens(client, jwt)

    assert [token["id"] for token in listed] == mine[::-1]  # newest first
    assert [token["name"] for token in listed] == ["two", "one"]
    assert theirs["id"] not in [token["id"] for token in listed]
    assert theirs["token"] not in str(listed)
    assert [token["id"] for token in tokens(client, stranger)] == [theirs["id"]]


def test_revoke(client, make_user):
    _, jwt = make_user()
    secret = create(client, jwt).json()["token"]
    token_id = tokens(client, jwt)[0]["id"]
    assert client.get(f"{API}/transactions/", headers=auth(secret)).status_code == 200

    response = client.delete(f"{API}/tokens/{token_id}", headers=auth(jwt))

    assert response.status_code == 204, response.text
    assert response.content == b""
    assert tokens(client, jwt)[0]["revoked_at"] is not None
    refused = client.get(f"{API}/transactions/", headers=auth(secret))
    assert refused.status_code == 401
    assert refused.json()["detail"] == "Invalid or revoked token."


def test_revoke_is_idempotent_and_404_for_foreign_tokens(client, make_user):
    _, jwt = make_user()
    _, stranger = make_user()
    token_id = create(client, jwt).json()["id"]

    assert client.delete(f"{API}/tokens/{token_id}", headers=auth(jwt)).status_code == 204
    revoked_at = tokens(client, jwt)[0]["revoked_at"]
    assert revoked_at is not None

    # Again: nothing left to do, but still the owner's token.
    assert client.delete(f"{API}/tokens/{token_id}", headers=auth(jwt)).status_code == 204
    assert tokens(client, jwt)[0]["revoked_at"] == revoked_at

    # Somebody else's token answers like an unknown one, so existence does not leak.
    for jwt_, token_id_ in ((stranger, token_id), (jwt, 999999)):
        response = client.delete(f"{API}/tokens/{token_id_}", headers=auth(jwt_))

        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Token not found."
    assert len(tokens(client, jwt)) == 1


@pytest.mark.parametrize(
    "scopes",
    [["read", "write:rules"], ["write:imports", "read"], EVERY_WRITE_SCOPE],
    ids=["one-write", "another-order", "every-write"],
)
def test_create_grants_read_and_the_write_scopes(client, make_user, db, scopes):
    _, jwt = make_user()

    response = create(client, jwt, scopes=scopes)

    assert response.status_code == 201, response.text
    assert response.json()["scopes"] == sorted(set(scopes))  # normalised: sorted, de-duplicated
    assert db.query(ApiToken).one().scopes == sorted(set(scopes))


def test_propose_is_the_only_known_scope_a_token_cannot_hold():
    """Since M2 everything but propose can be granted; propose opens with M3."""
    assert set(AVAILABLE_SCOPES) == set(EVERY_WRITE_SCOPE)
    assert set(ALL_SCOPES) - set(AVAILABLE_SCOPES) == {"propose"}


@pytest.mark.parametrize(
    "scopes, expected",
    [
        (["propose", "read"], PROPOSE_REFUSAL),
        (EVERY_SCOPE, PROPOSE_REFUSAL),
        (["propose"], "Every token needs the 'read' scope."),  # the rule about read comes first, as for any set without it
    ],
    ids=["propose", "every", "propose-alone"],
)
def test_create_refuses_propose_until_m3(client, make_user, db, scopes, expected):
    _, jwt = make_user()

    response = create(client, jwt, scopes=scopes)

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == expected
    assert db.query(ApiToken).count() == 0
    assert db.query(AuditLog).count() == 0


def test_create_audit_entry_names_the_write_scopes(client, make_user, db):
    _, jwt = make_user()

    response = create(client, jwt, scopes=["write:budgets", "read", "write:rules"])

    assert response.status_code == 201, response.text
    entry = db.query(AuditLog).one()
    assert entry.after["scopes"] == ["read", "write:budgets", "write:rules"]
    assert entry.after["scopes"] == response.json()["scopes"]


def test_a_write_token_passes_the_guard_for_its_routes_and_is_403_without_the_scope(client, make_user, db):
    """The guard reads the stored scopes per request: what the token was granted on create is what it may do."""
    _, jwt = make_user()
    food = create_category(client, jwt, "Food")
    secret = create(client, jwt, scopes=["read", "write:categories"]).json()["token"]

    made = client.post(f"{API}/categories/", headers=auth(secret), json={"name": "Agent made"})
    assert made.status_code == 201, made.text
    assert client.get(f"{API}/transactions/", headers=auth(secret)).status_code == 200

    for method, path, body, scope in (
        ("post", f"{API}/rules/", {"name": "r", "pattern": "cof", "category_id": food["id"]}, "write:rules"),
        ("post", f"{API}/transactions/", {"date": "2026-01-05", "amount": "-12.50", "description": "Coffee"}, "write:transactions"),
        ("put", f"{API}/budgets/1", {"amount": "10.00"}, "write:budgets"),
    ):
        refused = client.request(method.upper(), path, headers=auth(secret), json=body)
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"] == f"Token lacks scope '{scope}'."

    entry = db.query(AuditLog).filter(AuditLog.action == "category.create").one()
    assert (entry.actor, entry.api_token_id) == ("agent", db.query(ApiToken).one().id)
    assert "Agent made" in [c["name"] for c in client.get(f"{API}/categories/", headers=auth(jwt)).json()]
    assert [e.action for e in db.query(AuditLog).order_by(AuditLog.id).all()] == ["token.create", "category.create"]


@pytest.mark.parametrize(
    "scopes, expected",
    [
        (["read", "write:unknown"], "Unknown scopes: write:unknown."),
        (["write:rules"], "Every token needs the 'read' scope."),
        ([], ["body", "scopes"]),  # pydantic's own refusal: at least one scope
    ],
    ids=["unknown", "without-read", "empty"],
)
def test_create_refuses_unknown_or_empty_scopes(client, make_user, db, scopes, expected):
    _, jwt = make_user()

    response = create(client, jwt, scopes=scopes)

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert (detail if isinstance(expected, str) else detail[0]["loc"]) == expected
    assert db.query(ApiToken).count() == 0


@pytest.mark.parametrize("days", [0, 5000], ids=["zero", "beyond-ten-years"])
def test_create_with_invalid_expiry_is_422(client, make_user, db, days):
    _, jwt = make_user()

    response = create(client, jwt, expires_in_days=days)

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "expires_in_days"]
    assert db.query(ApiToken).count() == 0


@pytest.mark.parametrize("days", ["5", 5.0, True], ids=["string", "float", "bool"])
def test_create_refuses_an_expiry_that_is_not_an_integer(client, make_user, db, days):
    # Nothing is coerced: a client sends an integer or leaves the field out.
    _, jwt = make_user()

    response = create(client, jwt, expires_in_days=days)

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "expires_in_days"]
    assert db.query(ApiToken).count() == 0


def test_create_accepts_an_integer_expiry(client, make_user):
    _, jwt = make_user()

    response = create(client, jwt, expires_in_days=5)

    assert response.status_code == 201, response.text
    assert response.json()["expires_at"] is not None


def test_create_strips_the_token_name(client, make_user):
    _, jwt = make_user()

    response = create(client, jwt, name="  cli  ")

    assert response.status_code == 201, response.text
    assert response.json()["name"] == "cli"


def test_create_refuses_a_blank_token_name(client, make_user, db):
    _, jwt = make_user()

    response = create(client, jwt, name="   ")

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "name"]
    assert db.query(ApiToken).count() == 0


def test_create_refuses_more_than_twenty_scopes(client, make_user, db):
    _, jwt = make_user()

    accepted = create(client, jwt, scopes=["read"] * 20)
    refused = create(client, jwt, scopes=["read"] * 21)

    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["scopes"] == ["read"]
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["loc"] == ["body", "scopes"]
    assert db.query(ApiToken).count() == 1


def test_create_writes_an_audit_entry(client, make_user, db):
    email, jwt = make_user()

    response = create(client, jwt, name="cli", expires_in_days=30, headers={"X-Request-ID": "req-12345678"})

    assert response.status_code == 201, response.text
    entry = db.query(AuditLog).one()
    assert (entry.user_id, entry.actor, entry.api_token_id) == (auth_service.get_by_email(db, email).id, "user", None)
    token_id = str(response.json()["id"])
    assert (entry.action, entry.resource_type, entry.resource_id) == ("token.create", "token", token_id)
    assert entry.before is None
    assert entry.after == {
        "name": "cli",
        "scopes": ["read"],
        "expires_at": datetime.fromisoformat(response.json()["expires_at"]).isoformat(),
        "limits": None,
    }
    assert entry.request_id == "req-12345678"


def test_create_audit_entry_names_the_limits(client, make_user, db):
    _, jwt = make_user()

    response = create(client, jwt, limits={"max_bulk": 5, "daily_writes": None})

    assert response.status_code == 201, response.text
    entry = db.query(AuditLog).one()
    assert entry.after == {
        "name": "cli",
        "scopes": ["read"],
        "expires_at": None,
        "limits": {"max_bulk": 5, "daily_writes": None},  # the stored form, as the listing shows it
    }


def test_revoke_writes_an_audit_entry(client, make_user, db):
    _, jwt = make_user()
    created = create(client, jwt, name="cli").json()  # never expires

    response = client.delete(f"{API}/tokens/{created['id']}", headers={**auth(jwt), "X-Request-ID": "req-12345678"})

    assert response.status_code == 204, response.text
    create_entry, revoke_entry = db.query(AuditLog).order_by(AuditLog.id).all()
    assert revoke_entry.action == "token.revoke"
    assert (revoke_entry.user_id, revoke_entry.actor, revoke_entry.api_token_id) == (
        create_entry.user_id, "user", None,
    )
    assert (revoke_entry.resource_type, revoke_entry.resource_id) == ("token", str(created["id"]))
    assert revoke_entry.before == {"name": "cli", "scopes": ["read"], "expires_at": None}
    assert revoke_entry.after is None
    assert revoke_entry.request_id == "req-12345678"


def test_second_revoke_writes_no_second_audit_entry(client, make_user, db):
    _, jwt = make_user()
    created = create(client, jwt, name="cli").json()

    assert client.delete(f"{API}/tokens/{created['id']}", headers=auth(jwt)).status_code == 204
    assert client.delete(f"{API}/tokens/{created['id']}", headers=auth(jwt)).status_code == 204

    assert [entry.action for entry in db.query(AuditLog).order_by(AuditLog.id).all()] == ["token.create", "token.revoke"]


def test_concurrent_revokes_write_one_audit_entry(client, make_user, db, before_revoke_write):
    """Two requests that both saw the token active: only the one whose write revoked it audits."""
    _, jwt = make_user()
    created = create(client, jwt, name="cli").json()

    def the_other_request_gets_there_first():
        with SessionLocal() as other:  # the second DELETE /tokens/<id> runs on its own connection
            user = other.query(User).one()
            ctx = AuthContext(user=user, actor="user", token_id=None, scopes=USER_SCOPES)
            token_service.revoke(other, created["id"], user.id)
            audit_service.record(other, ctx, "token.revoke", "token", created["id"], None, None, "other-request")
            other.commit()

    before_revoke_write(the_other_request_gets_there_first)

    response = client.delete(f"{API}/tokens/{created['id']}", headers=auth(jwt))

    assert response.status_code == 204, response.text
    entries = db.query(AuditLog).filter(AuditLog.action == "token.revoke").all()
    assert [entry.request_id for entry in entries] == ["other-request"]
    assert tokens(client, jwt)[0]["revoked_at"] is not None


def test_token_and_audit_are_written_together(client, make_user, db, monkeypatch):
    """A failed audit write leaves no half-done change behind: no new token, no revoked token."""
    _, jwt = make_user()
    kept = create(client, jwt, name="keep").json()

    def failing_record(*args, **kwargs):
        raise RuntimeError("the audit write failed")

    monkeypatch.setattr(audit_service, "record", failing_record)

    failed_create = create(client, jwt, name="new")
    assert failed_create.status_code == 500, failed_create.text
    assert failed_create.json()["code"] == "internal_error"
    failed_revoke = client.delete(f"{API}/tokens/{kept['id']}", headers=auth(jwt))
    assert failed_revoke.status_code == 500, failed_revoke.text

    listed = tokens(client, jwt)
    assert [token["id"] for token in listed] == [kept["id"]]
    assert listed[0]["revoked_at"] is None
    assert db.query(ApiToken).count() == 1
    assert [entry.action for entry in db.query(AuditLog).all()] == ["token.create"]  # only the one from before
    assert client.get(f"{API}/transactions/", headers=auth(kept["token"])).status_code == 200


def test_agent_token_cannot_list_tokens(client, make_user, db):
    email, jwt = make_user()
    create(client, jwt, name="mine")
    _, secret = token_service.create(db, auth_service.get_by_email(db, email).id, "agent", EVERY_SCOPE, None)

    response = client.get(f"{API}/tokens/", headers=auth(secret))

    assert response.status_code == 403
    assert response.json()["detail"] == "Not allowed with an agent token."


def test_token_row_vanishing_before_the_context_is_built_is_401(client, make_user, db, monkeypatch):
    """The owner deletes the account right after the throttle write; the context's first read of the row finds it gone."""
    email, _ = make_user()
    user = auth_service.get_by_email(db, email)
    secret = token_service.create(db, user.id, "cli", ["read"], None)[1]
    real_verify = token_service.verify

    def verify_then_the_owner_leaves(session, candidate):
        row = real_verify(session, candidate)  # commits the throttle write, so the row is expired afterwards
        with SessionLocal() as other:  # the DELETE /auth/me request runs on its own connection
            auth_service.delete_account(other, other.get_one(User, user.id), PASSWORD)
        return row

    monkeypatch.setattr(token_service, "verify", verify_then_the_owner_leaves)

    response = client.get(f"{API}/transactions/", headers=auth(secret))

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or revoked token."
    assert response.headers["WWW-Authenticate"] == "Bearer"
