"""Paths no agent token reaches whatever its scopes, for the methods that write: the import history and the default preset."""
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from app.api.deps import AuthContext
from app.api.scopes import scope_guard
from app.database import SessionLocal
from app.main import app
from app.models import ApiToken
from app.services.auth_service import auth_service
from app.services.token_service import token_service
from helpers import API, auth, upload_csv

IMPORTS_WRITER = ["read", "write:imports"]


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def agent(db, email: str, scopes: list[str]) -> str:
    user = auth_service.get_by_email(db, email)
    _, secret = token_service.create(db, user.id, "test agent", scopes, None)
    return secret


def preset(client, token: str, name: str = "bank") -> dict:
    r = client.post(f"{API}/presets/", headers=auth(token), json={"name": name, "profile": {"delimiter": ";"}})
    assert r.status_code == 201, r.text
    return r.json()


def test_agent_cannot_clear_the_import_history(client, make_user, db):
    email, jwt = make_user()
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Supermarkt"]])
    secret = agent(db, email, IMPORTS_WRITER)

    response = client.delete(f"{API}/imports/", headers=auth(secret))

    assert response.status_code == 403
    assert response.json()["detail"] == "Not allowed with an agent token."
    assert len(client.get(f"{API}/imports/", headers=auth(jwt)).json()) == 1


def test_agent_cannot_touch_the_default_preset(client, make_user, db):
    email, _ = make_user()
    secret = agent(db, email, IMPORTS_WRITER)
    made = preset(client, secret)  # write:imports still lets the agent manage presets

    for response in (
        client.post(f"{API}/presets/{made['id']}/set-default", headers=auth(secret)),
        client.delete(f"{API}/presets/default", headers=auth(secret)),
    ):
        assert response.status_code == 403
        assert response.json()["detail"] == "Not allowed with an agent token."

    listed = client.get(f"{API}/presets/", headers=auth(secret)).json()
    assert [(p["id"], p["is_default"]) for p in listed] == [(made["id"], False)]
    renamed = client.put(f"{API}/presets/{made['id']}", headers=auth(secret), json={"name": "sparkasse"})
    assert renamed.status_code == 200, renamed.text


def test_reading_the_default_preset_stays_a_normal_read(client, make_user, db):
    email, _ = make_user()
    read_only = agent(db, email, ["read"])
    user = auth_service.get_by_email(db, email)
    token_id = db.query(ApiToken).one().id
    ctx = AuthContext(user=user, actor="agent", token_id=token_id, scopes=frozenset({"read"}))

    for method, path in (("GET", "/api/v1/presets/default"), ("GET", "/api/v1/presets/7/set-default"), ("GET", "/api/v1/imports/")):
        scope_guard(Request({"type": "http", "method": method, "path": path, "headers": []}), ctx)  # read: passes

    for method, path in (
        ("DELETE", "/api/v1/presets/default"),
        ("POST", "/api/v1/presets/7/set-default"),
        ("DELETE", "/api/v1/imports/"),
    ):
        with pytest.raises(HTTPException) as refused:
            scope_guard(Request({"type": "http", "method": method, "path": path, "headers": []}), ctx)
        assert (refused.value.status_code, refused.value.detail) == (403, "Not allowed with an agent token.")

    # Over HTTP the guard does not answer a GET on the default preset (no such route today, so 405 at most).
    response = client.get(f"{API}/presets/default", headers=auth(read_only))
    assert response.status_code != 403


def test_the_never_paths_count_behind_a_root_path(client, make_user, db):
    email, _ = make_user()
    secret = agent(db, email, IMPORTS_WRITER)
    made = preset(client, secret)

    with TestClient(app, root_path="/fzw") as proxied:
        response = proxied.post(f"/fzw{API}/presets/{made['id']}/set-default", headers=auth(secret))

    assert response.status_code == 403
    assert response.json()["detail"] == "Not allowed with an agent token."


def test_user_session_still_clears_the_history_and_sets_the_default(client, make_user):
    _, jwt = make_user()
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Supermarkt"]])
    made = preset(client, jwt)

    assert client.delete(f"{API}/imports/", headers=auth(jwt)).status_code == 204
    assert client.post(f"{API}/presets/{made['id']}/set-default", headers=auth(jwt)).status_code == 200
    assert client.delete(f"{API}/presets/default", headers=auth(jwt)).status_code == 204
    assert client.get(f"{API}/presets/", headers=auth(jwt)).json()[0]["is_default"] is False
