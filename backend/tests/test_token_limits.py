"""Limits on an agent token: stored overrides validated by limits_service, merged with the defaults in every listing."""
import pytest
from sqlalchemy import update

from app.config import AGENT_LIMITS
from app.main import app
from app.models import ApiToken
from app.schemas.token import TokenLimits
from helpers import auth

API = "/api/v1"
PASSWORD = "test-password-123"  # what conftest's make_user registers with


@pytest.fixture
def db():
    from app.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def create(client, jwt, **overrides):
    payload = {"name": "cli", "scopes": ["read"], "expires_in_days": None, "password": PASSWORD, **overrides}
    return client.post(f"{API}/tokens/", headers=auth(jwt), json=payload)


def test_create_with_limits_stores_and_echoes_them(client, make_user, db):
    _, jwt = make_user()

    response = create(
        client, jwt, limits={"max_bulk": 5, "daily_writes": None, "allow_delete": True, "budget_max_change_abs": "150.5"}
    )

    assert response.status_code == 201, response.text
    stored = {"max_bulk": 5, "daily_writes": None, "allow_delete": True, "budget_max_change_abs": "150.50"}
    assert response.json()["limits"] == stored  # the service's form: amounts as decimal strings with two places
    assert response.json()["effective_limits"] == {**AGENT_LIMITS, **stored}
    assert db.query(ApiToken).one().limits == stored
    listed = client.get(f"{API}/tokens/", headers=auth(jwt)).json()
    assert (listed[0]["limits"], listed[0]["effective_limits"]) == (stored, {**AGENT_LIMITS, **stored})


def test_create_without_limits_gets_the_defaults(client, make_user):
    _, jwt = make_user()

    response = create(client, jwt)

    assert response.status_code == 201, response.text
    assert response.json()["limits"] is None
    assert response.json()["effective_limits"] == AGENT_LIMITS
    assert client.get(f"{API}/tokens/", headers=auth(jwt)).json()[0]["effective_limits"] == AGENT_LIMITS


def test_a_stored_null_removes_the_limit(client, make_user):
    _, jwt = make_user()

    response = create(client, jwt, limits={"daily_writes": None, "budget_max_change_pct": 0})

    assert response.status_code == 201, response.text
    assert response.json()["effective_limits"] == {
        **AGENT_LIMITS, "daily_writes": None, "budget_max_change_pct": 0,
    }


@pytest.mark.parametrize(
    "limits, message",
    [
        ({"no_such_limit": 1}, "Unknown limit: no_such_limit."),
        ({"max_bulk": 0}, "Limit max_bulk must be at least 1."),
        ({"max_bulk": "5"}, "Limit max_bulk must be a whole number or null."),
        ({"daily_writes": -1}, "Limit daily_writes must be at least 0."),
        ({"budget_max_change_abs": "1,00"}, "Limit budget_max_change_abs must be an amount."),
        ({"budget_max_change_pct": -1}, "Limit budget_max_change_pct must be at least 0."),
        ({"allow_delete": "yes"}, "Limit allow_delete must be true or false (or null)."),
    ],
    ids=["unknown", "zero-bulk", "string-bulk", "negative-writes", "grouped-amount", "negative-pct", "string-bool"],
)
def test_limits_refused_by_the_service_are_422_with_its_message(client, make_user, db, limits, message):
    _, jwt = make_user()

    response = create(client, jwt, limits=limits)

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == message  # a plain string, like the scope refusals
    assert db.query(ApiToken).count() == 0


@pytest.mark.parametrize("limits", ["everywhere", 5, [1]], ids=["string", "number", "list"])
def test_limits_that_are_not_an_object_are_a_request_validation_error(client, make_user, db, limits):
    _, jwt = make_user()

    response = create(client, jwt, limits=limits)

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "limits"]
    assert db.query(ApiToken).count() == 0


def test_the_document_describes_the_limits_by_key():
    """The body's `limits` is a plain object to pydantic; the document still names the keys and forbids others."""
    spec = app.openapi()
    body = spec["paths"]["/api/v1/tokens/"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    schema = spec["components"]["schemas"][body["$ref"].rsplit("/", 1)[-1]]
    limits = schema["properties"]["limits"]["anyOf"][0]

    assert limits["additionalProperties"] is False
    assert set(limits["properties"]) == set(AGENT_LIMITS)
    assert limits["properties"]["max_bulk"]["anyOf"][0]["minimum"] == 1
    assert limits["properties"]["daily_writes"]["anyOf"][0]["minimum"] == 0


@pytest.mark.parametrize(
    "value",
    [{"no_such_limit": 1}, {"max_bulk": 0}, {"max_bulk": "5"}, {"allow_delete": 1}, {"budget_max_change_pct": -1}],
    ids=["unknown", "zero-bulk", "string-bulk", "int-bool", "negative-pct"],
)
def test_token_limits_model_is_strict(value):
    with pytest.raises(ValueError):
        TokenLimits(**value)


def test_token_limits_model_accepts_every_key_as_null_or_its_value():
    every = {"max_bulk": 1, "budget_max_change_pct": 0, "budget_max_change_abs": "0.00", "daily_writes": 0, "allow_delete": False}
    assert TokenLimits(**every).model_dump() == every
    assert TokenLimits(**{key: None for key in every}).model_dump() == {key: None for key in every}
    assert TokenLimits().model_dump() == {key: None for key in every}


@pytest.mark.parametrize("stored", [["corrupt"], "corrupt", 5, True], ids=["list", "string", "number", "bool"])
def test_a_corrupt_stored_limits_column_never_breaks_the_listing(client, make_user, db, stored):
    """Only a direct DB write puts anything but a dict or null there; the API shows it as no overrides and the defaults."""
    _, jwt = make_user()
    created_token = create(client, jwt, limits={"max_bulk": 5})
    assert created_token.status_code == 201, created_token.text
    token_id = created_token.json()["id"]
    db.execute(update(ApiToken.__table__).where(ApiToken.id == token_id).values(limits=stored))
    db.commit()

    listed = client.get(f"{API}/tokens/", headers=auth(jwt))

    assert listed.status_code == 200, listed.text
    assert (listed.json()[0]["limits"], listed.json()[0]["effective_limits"]) == (None, AGENT_LIMITS)
    # The lifecycle routes answer as for any token; the next edit stores a sound value again.
    path = f"{API}/tokens/{token_id}"
    for method, suffix, body in (("post", "pause", None), ("post", "resume", None), ("patch", "", {"name": "renamed"})):
        response = client.request(method.upper(), f"{path}{('/' + suffix) if suffix else ''}", headers=auth(jwt), json=body)

        assert response.status_code == 200, response.text
        assert response.json()["limits"] is None
    reset = client.patch(path, headers=auth(jwt), json={"limits": None})

    assert (reset.status_code, reset.json()["limits"]) == (200, None)
    assert db.query(ApiToken).filter(ApiToken.id == token_id).one().limits is None
