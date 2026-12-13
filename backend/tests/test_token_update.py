"""Editing an agent token: name, scopes and limits change in place, audited in the same transaction; the secret stays."""
import pytest

from app.config import AGENT_LIMITS
from app.database import SessionLocal
from app.models import ApiToken, AuditLog
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service
from app.services.token_service import token_service
from helpers import auth, create_category

API = "/api/v1"
PASSWORD = "test-password-123"  # what conftest's make_user registers with
PROPOSE_REFUSAL = "The propose scope is not available before milestone M3."
EVERY_SCOPE = [
    "read",
    "propose",
    "write:transactions",
    "write:rules",
    "write:categories",
    "write:budgets",
    "write:imports",
]


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def create(client, jwt, **overrides):
    payload = {"name": "cli", "scopes": ["read"], "expires_in_days": None, "password": PASSWORD, **overrides}
    return client.post(f"{API}/tokens/", headers=auth(jwt), json=payload)


def listed(client, jwt) -> list[dict]:
    response = client.get(f"{API}/tokens/", headers=auth(jwt))
    assert response.status_code == 200, response.text
    return response.json()


def update(client, jwt, token_id, body, headers=None):
    return client.patch(f"{API}/tokens/{token_id}", headers={**auth(jwt), **(headers or {})}, json=body)


def created(client, jwt, **overrides) -> dict:
    response = create(client, jwt, **overrides)
    assert response.status_code == 201, response.text
    return response.json()


def update_entries(db) -> list[AuditLog]:
    return db.query(AuditLog).filter(AuditLog.action == "token.update").order_by(AuditLog.id).all()


def test_rename(client, make_user, db):
    _, jwt = make_user()
    token = created(client, jwt)
    assert client.get(f"{API}/transactions/", headers=auth(token["token"])).status_code == 200

    response = update(client, jwt, token["id"], {"name": "  nightly import  "})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "nightly import"
    assert "token" not in body
    # Nothing else moved: same row, same scopes, limits and dates as on creation.
    assert {key: body[key] for key in body if key not in ("name", "last_used_at")} == {
        key: value for key, value in token.items() if key not in ("name", "token", "last_used_at")
    }
    assert listed(client, jwt)[0]["name"] == "nightly import"
    assert db.query(ApiToken).one().name == "nightly import"
    assert client.get(f"{API}/transactions/", headers=auth(token["token"])).status_code == 200  # the secret lives on


@pytest.mark.parametrize(
    "scopes, expected",
    [
        (["read", "read"], ["read"]),
        (["read", "write:rules"], ["read", "write:rules"]),
        (["propose", "read"], PROPOSE_REFUSAL),
        (["write:rules"], "Every token needs the 'read' scope."),
        (["read", "write:unknown"], "Unknown scopes: write:unknown."),
    ],
    ids=["normalised", "write", "propose", "without-read", "unknown"],
)
def test_scopes_are_validated_as_on_create(client, make_user, db, scopes, expected):
    _, jwt = make_user()
    token = created(client, jwt)

    response = update(client, jwt, token["id"], {"scopes": scopes})

    if isinstance(expected, list):
        assert response.status_code == 200, response.text
        assert response.json()["scopes"] == expected
        assert db.query(ApiToken).one().scopes == expected
    else:
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == expected
        assert listed(client, jwt)[0]["scopes"] == ["read"]
        assert update_entries(db) == []  # refused means nothing changed, so nothing to audit


def test_update_to_a_write_scope_is_audited_and_unlocks_the_guard_at_once(client, make_user, db):
    """The scopes are judged per request off the stored row: the same secret is refused before the change and
    allowed after it, for the scope granted and for no other; the audit row names both sets."""
    _, jwt = make_user()
    food = create_category(client, jwt, "Food")
    token = created(client, jwt)
    secret = token["token"]
    rule = {"name": "r", "pattern": "cof", "category_id": food["id"]}
    assert client.post(f"{API}/categories/", headers=auth(secret), json={"name": "Agent attempt"}).status_code == 403

    granted = update(client, jwt, token["id"], {"scopes": ["write:categories", "read"]}, headers={"X-Request-ID": "req-scopes-0001"})

    assert granted.status_code == 200, granted.text
    assert granted.json()["scopes"] == ["read", "write:categories"]
    assert "token" not in granted.json()  # the secret is not shown again; the old one stays valid
    made = client.post(f"{API}/categories/", headers=auth(secret), json={"name": "Agent made"})
    assert made.status_code == 201, made.text
    refused = client.post(f"{API}/rules/", headers=auth(secret), json=rule)
    assert (refused.status_code, refused.json()["detail"]) == (403, "Token lacks scope 'write:rules'.")
    entry = update_entries(db)[0]
    assert (entry.before, entry.after) == (
        {"name": "cli", "scopes": ["read"], "limits": None},
        {"name": "cli", "scopes": ["read", "write:categories"], "limits": None},
    )
    assert entry.request_id == "req-scopes-0001"

    # Taken away again: the same secret is refused from here on, and the row says so.
    taken = update(client, jwt, token["id"], {"scopes": ["read"]}, headers={"X-Request-ID": "req-scopes-0002"})

    assert taken.status_code == 200, taken.text
    assert client.post(f"{API}/categories/", headers=auth(secret), json={"name": "Again"}).status_code == 403
    granted_state = {"name": "cli", "scopes": ["read", "write:categories"], "limits": None}
    read_state = {"name": "cli", "scopes": ["read"], "limits": None}
    assert [(e.before, e.after, e.request_id) for e in update_entries(db)] == [
        (read_state, granted_state, "req-scopes-0001"),
        (granted_state, read_state, "req-scopes-0002"),
    ]
    assert [e.action for e in db.query(AuditLog).order_by(AuditLog.id).all()] == ["token.create", "token.update", "category.create", "token.update"]


def test_every_write_scope_can_be_set_in_one_update(client, make_user, db):
    _, jwt = make_user()
    token = created(client, jwt, scopes=["read", "write:rules"])
    every = ["write:imports", "read", "write:budgets", "write:categories", "write:transactions", "write:rules"]

    response = update(client, jwt, token["id"], {"scopes": every})

    assert response.status_code == 200, response.text
    assert response.json()["scopes"] == sorted(every)
    assert update_entries(db)[0].after == {"name": "cli", "scopes": sorted(every), "limits": None}


def test_empty_scopes_are_a_request_validation_error(client, make_user):
    _, jwt = make_user()
    token = created(client, jwt)

    response = update(client, jwt, token["id"], {"scopes": []})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "scopes"]
    assert listed(client, jwt)[0]["scopes"] == ["read"]


def test_set_and_reset_limits(client, make_user, db):
    _, jwt = make_user()
    token = created(client, jwt)

    limited = update(client, jwt, token["id"], {"limits": {"max_bulk": 5, "daily_writes": None}})

    assert limited.status_code == 200, limited.text
    assert limited.json()["limits"] == {"max_bulk": 5, "daily_writes": None}
    assert limited.json()["effective_limits"] == {**AGENT_LIMITS, "max_bulk": 5, "daily_writes": None}
    assert db.query(ApiToken).one().limits == {"max_bulk": 5, "daily_writes": None}

    reset = update(client, jwt, token["id"], {"limits": None})

    assert reset.status_code == 200, reset.text
    assert (reset.json()["limits"], reset.json()["effective_limits"]) == (None, AGENT_LIMITS)
    assert db.query(ApiToken).one().limits is None


def test_bad_limits_are_422_with_the_services_message(client, make_user):
    _, jwt = make_user()
    token = created(client, jwt, limits={"max_bulk": 3})

    response = update(client, jwt, token["id"], {"limits": {"nope": 1}})

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Unknown limit: nope."
    assert listed(client, jwt)[0]["limits"] == {"max_bulk": 3}


@pytest.mark.parametrize(
    "amount",
    ["1e30", "1e26", 1e26, 10**27, " 5", "1_000", "１２", -0.0],
    ids=["exponent-string", "exponent-string-26", "number", "long-integer", "space", "underscore", "unicode-digits", "negative-zero"],
)
def test_an_amount_that_cannot_be_stored_is_422_never_500(client, make_user, amount):
    """The create path refuses it before anything is written; the stored token stays as it was on update."""
    _, jwt = make_user()
    token = created(client, jwt, limits={"max_bulk": 3})

    created_response = create(client, jwt, name="second", limits={"budget_max_change_abs": amount})
    patched = update(client, jwt, token["id"], {"limits": {"budget_max_change_abs": amount}})

    if amount == -0.0:  # storable: a zero is a zero, whichever sign the float carried
        assert created_response.status_code == 201, created_response.text
        assert created_response.json()["limits"] == {"budget_max_change_abs": "0.00"}
        assert (patched.status_code, patched.json()["limits"]) == (200, {"budget_max_change_abs": "0.00"})
    else:
        for response in (created_response, patched):
            assert response.status_code == 422, response.text
            assert response.json() == {"detail": "Limit budget_max_change_abs must be an amount."}
        assert [entry["name"] for entry in listed(client, jwt)] == ["cli"]
        assert listed(client, jwt)[0]["limits"] == {"max_bulk": 3}


def test_every_field_at_once(client, make_user, db):
    _, jwt = make_user()
    token = created(client, jwt)

    response = update(client, jwt, token["id"], {"name": "agent", "scopes": ["read"], "limits": {"allow_delete": True}})

    assert response.status_code == 200, response.text
    assert (response.json()["name"], response.json()["scopes"], response.json()["limits"]) == ("agent", ["read"], {"allow_delete": True})
    stored = db.query(ApiToken).one()
    assert (stored.name, stored.scopes, stored.limits) == ("agent", ["read"], {"allow_delete": True})
    assert client.get(f"{API}/transactions/", headers=auth(token["token"])).status_code == 200  # the secret lives on


def test_empty_body_is_422(client, make_user, db):
    _, jwt = make_user()
    token = created(client, jwt)

    response = update(client, jwt, token["id"], {})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body"]
    assert response.json()["detail"][0]["msg"] == "Value error, Send at least one of name, scopes and limits."
    assert listed(client, jwt)[0]["name"] == "cli"


@pytest.mark.parametrize("field", ["name", "scopes"])
def test_null_name_or_scopes_is_422(client, make_user, field):
    _, jwt = make_user()
    token = created(client, jwt)

    response = update(client, jwt, token["id"], {field: None})

    assert response.status_code == 422, response.text
    assert f"{field} cannot be null." in response.text
    assert listed(client, jwt)[0][field] == token[field]


def test_blank_name_is_422(client, make_user):
    _, jwt = make_user()
    token = created(client, jwt)

    response = update(client, jwt, token["id"], {"name": "   "})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "name"]
    assert listed(client, jwt)[0]["name"] == "cli"


def test_foreign_or_unknown_token_is_404(client, make_user):
    _, jwt = make_user()
    _, stranger = make_user()
    token = created(client, jwt)

    for who, which in ((stranger, token["id"]), (jwt, 999999)):
        response = update(client, who, which, {"name": "theirs"})

        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Token not found."
    assert listed(client, jwt)[0]["name"] == "cli"


def test_agent_token_cannot_update(client, make_user, db):
    email, jwt = make_user()
    token = created(client, jwt)
    _, secret = token_service.create(db, auth_service.get_by_email(db, email).id, "agent", EVERY_SCOPE, None)

    response = update(client, secret, token["id"], {"name": "agent"})

    assert response.status_code == 403
    assert response.json()["detail"] == "Not allowed with an agent token."
    assert db.query(ApiToken).filter(ApiToken.id == token["id"]).one().name == "cli"


def test_update_writes_the_audit_entry(client, make_user, db):
    email, jwt = make_user()
    token = created(client, jwt, name="cli")

    response = update(
        client, jwt, token["id"], {"name": "agent", "limits": {"max_bulk": 5}}, headers={"X-Request-ID": "req-update-0001"}
    )

    assert response.status_code == 200, response.text
    entry = update_entries(db)[0]
    assert len(update_entries(db)) == 1
    assert (entry.user_id, entry.actor, entry.api_token_id) == (auth_service.get_by_email(db, email).id, "user", None)
    assert (entry.action, entry.resource_type, entry.resource_id) == ("token.update", "token", str(token["id"]))
    assert entry.before == {"name": "cli", "scopes": ["read"], "limits": None}
    assert entry.after == {"name": "agent", "scopes": ["read"], "limits": {"max_bulk": 5}}
    assert entry.request_id == "req-update-0001"


def test_same_values_answer_200_and_write_no_audit_entry(client, make_user, db):
    _, jwt = make_user()
    token = created(client, jwt, limits={"max_bulk": 5})

    for body in ({"name": "cli"}, {"scopes": ["read"]}, {"limits": {"max_bulk": 5}}):
        response = update(client, jwt, token["id"], body)

        assert response.status_code == 200, response.text
    assert update_entries(db) == []
    assert [entry.action for entry in db.query(AuditLog).order_by(AuditLog.id).all()] == ["token.create"]


def test_update_and_audit_are_written_together(client, make_user, db, monkeypatch):
    """A failed audit write leaves the token exactly as it was: name, scopes and limits."""
    _, jwt = make_user()
    token = created(client, jwt, name="keep", limits={"max_bulk": 5})

    def failing_record(*args, **kwargs):
        raise RuntimeError("the audit write failed")

    monkeypatch.setattr(audit_service, "record", failing_record)

    response = update(client, jwt, token["id"], {"name": "changed", "limits": None})

    assert response.status_code == 500, response.text
    assert response.json()["code"] == "internal_error"
    stored = db.query(ApiToken).one()
    assert (stored.name, stored.limits) == ("keep", {"max_bulk": 5})
    assert listed(client, jwt)[0]["name"] == "keep"
    assert [entry.action for entry in db.query(AuditLog).order_by(AuditLog.id).all()] == ["token.create"]
