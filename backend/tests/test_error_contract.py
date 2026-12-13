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
