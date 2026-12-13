"""Machine-readable errors: every response carries a request id, ApiError adds a stable code."""
import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from helpers import auth


@pytest.fixture
def error_app():
    from app.api.errors import ApiError, RequestIdMiddleware

    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.get("/boom")
    def boom():
        raise ApiError(409, "duplicate", "Category already exists.")

    @app.get("/crash")
    def crash():
        raise RuntimeError("something is broken")

    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def test_api_error_answer_has_code_and_request_id(error_app):
    response = error_app.get("/boom", headers={"X-Request-ID": "req-12345678"})

    assert response.status_code == 409
    assert response.json() == {"detail": "Category already exists.", "code": "duplicate", "request_id": "req-12345678"}
    assert response.headers["X-Request-ID"] == "req-12345678"


def test_unhandled_error_is_a_json_500_with_request_id(error_app):
    response = error_app.get("/crash")

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "internal_error"
    assert body["request_id"] == response.headers["X-Request-ID"]


def test_request_id_is_generated_when_absent(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert re.fullmatch(r"[0-9a-f]{32}", response.headers["X-Request-ID"])


def test_unusable_request_id_is_replaced(client):
    response = client.get("/health", headers={"X-Request-ID": "forged\nvalue"})

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] != "forged\nvalue"


def test_existing_http_exception_keeps_detail_string(client, make_user):
    _, token = make_user()
    response = client.get("/api/v1/categories/999999", headers=auth(token))

    assert response.status_code == 404
    assert response.json()["detail"] == "Category not found."
    assert "X-Request-ID" in response.headers


@pytest.mark.parametrize("literal", ["1e99999999", "NaN", "Infinity", "-Infinity"])
def test_non_finite_json_number_is_a_422_not_a_500(client, make_user, literal):
    # JSON has no way to write inf or nan, but Python's parser accepts these
    # literals. The rejected input used to be echoed into the 422 body as a
    # float, which no JSON encoder may write, so the 422 itself crashed into a 500.
    _, token = make_user()
    body = f'{{"date": "2026-01-05", "description": "x", "amount": {literal}}}'.encode()

    response = client.post(
        "/api/v1/transactions/", content=body, headers={**auth(token), "Content-Type": "application/json"}
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail[0]["loc"] == ["body", "amount"]
    assert "X-Request-ID" in response.headers
    assert client.get("/api/v1/transactions/", headers=auth(token)).json()["items"] == []


SECRET = "hunter2-the-secret"

@pytest.mark.parametrize(
    "method, path, body, field, secret",
    [
        pytest.param("post", "/api/v1/auth/login", {"email": "user@example.com", "password": [SECRET]}, "password", SECRET, id="login-list-password"),
        pytest.param("post", "/api/v1/auth/login", {"email": "user@example.com", "password": 24681012}, "password", "24681012", id="login-number-password"),
        pytest.param("post", "/api/v1/tokens/", {"name": "cli", "scopes": ["read"], "expires_in_days": None, "password": None}, "password", "", id="token-null-password"),
        # too short for the profile's new_password, whose name ends in password too
        pytest.param("patch", "/api/v1/auth/me", {"new_password": "s3cret!"}, "new_password", "s3cret!", id="profile-new-password"),
    ],
)
def test_rejected_secret_is_not_echoed_in_the_422(client, make_user, method, path, body, field, secret):
    """The secret field itself fails validation, so pydantic's `input` would be its value."""
    _, jwt = make_user()

    response = client.request(method.upper(), path, json=body, headers=auth(jwt))

    assert response.status_code == 422, response.text
    error = response.json()["detail"][0]
    assert error["loc"] == ["body", field]
    assert "input" not in error, error  # the entry keeps its type, loc, msg and ctx; the input is dropped
    if secret:  # a null password has no value to look for
        assert secret not in response.text


@pytest.mark.parametrize(
    "body, echoed",
    [
        pytest.param({"password": SECRET}, {}, id="missing-field-echoes-the-body"),
        pytest.param([{"email": "user@example.com", "password": SECRET}], [{"email": "user@example.com"}], id="body-level-echoes-the-list"),
    ],
)
def test_secret_inside_an_echoed_body_is_dropped(client, body, echoed):
    """A missing-field or body-level error echoes the whole body as `input`; the secret keys go, the rest stays."""
    response = client.post("/api/v1/auth/login", json=body)

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["input"] == echoed
    assert SECRET not in response.text


def test_other_rejected_input_is_still_echoed(client):
    response = client.post("/api/v1/auth/register", json={"email": "not-an-email", "password": SECRET})

    assert response.status_code == 422, response.text
    error = response.json()["detail"][0]
    assert error["loc"] == ["body", "email"]
    assert error["input"] == "not-an-email"
    assert "ctx" in error  # untouched: only the input of a secret entry is dropped


def test_a_body_that_is_not_json_is_not_echoed(client):
    """A form post or broken JSON reaches validation as one string, which may carry a password anywhere."""
    form = client.post(
        "/api/v1/auth/login",
        data={"email": "user@example.com", "password": SECRET},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert form.status_code == 422, form.text
    assert SECRET not in form.text

    broken = client.post(
        "/api/v1/auth/login",
        content=b'{"email": "user@example.com", "password": "' + SECRET.encode() + b'"',
        headers={"Content-Type": "application/json"},
    )
    assert broken.status_code == 422, broken.text
    assert SECRET not in broken.text
