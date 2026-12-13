"""Agent tokens: read access within their scopes, never the user-only routes."""
import pytest
from fastapi import HTTPException, Request, routing
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.api.deps import USER_SCOPES, get_auth_context
from app.api.scopes import scope_guard
from app.database import SessionLocal
from app.main import app
from app.models import ApiToken
from app.services.auth_service import auth_service
from app.services.token_service import token_service
from helpers import auth, list_transactions, upload_csv

API = "/api/v1"
EVERY_SCOPE = [
    "read",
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


def agent_token(db, email: str, scopes: list[str]) -> str:
    """A token created directly through the service; the management routes come later."""
    user = auth_service.get_by_email(db, email)
    _, secret = token_service.create(db, user.id, "test agent", scopes, None)
    return secret


def test_agent_token_can_read_transactions(client, make_user, db):
    email, jwt = make_user()
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Supermarkt"]])
    _, stranger = make_user()
    upload_csv(client, stranger, [["2026-01-06", "-1.00", "Somebody else"]])
    secret = agent_token(db, email, ["read"])

    items = list_transactions(client, secret)

    assert len(items) == 1
    assert items[0]["description"] == "Supermarkt"


def test_agent_token_cannot_write_without_scope(client, make_user, db):
    email, jwt = make_user()
    secret = agent_token(db, email, ["read"])

    response = client.post(f"{API}/categories/", headers=auth(secret), json={"name": "Agent attempt"})

    assert response.status_code == 403
    assert response.json()["detail"] == "Token lacks scope 'write:categories'."
    names = [category["name"] for category in client.get(f"{API}/categories/", headers=auth(jwt)).json()]
    assert "Agent attempt" not in names


def test_revoked_token_is_401(client, make_user, db):
    email, _ = make_user()
    user = auth_service.get_by_email(db, email)
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)
    token_service.revoke(db, token.id, user.id)

    response = client.get(f"{API}/transactions/", headers=auth(secret))

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or revoked token."
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_unknown_agent_token_is_401(client, make_user):
    make_user()

    response = client.get(f"{API}/transactions/", headers=auth("fzw_" + "x" * 40))

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or revoked token."
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_paused_token_is_401(client, make_user, db):
    """Paused is not revoked: the secret is still valid, only out of service until the owner resumes it."""
    email, _ = make_user()
    user = auth_service.get_by_email(db, email)
    token, secret = token_service.create(db, user.id, "cli", ["read"], None)
    token_service.pause_if_active(db, token.id, user.id)

    response = client.get(f"{API}/transactions/", headers=auth(secret))

    assert response.status_code == 401
    assert response.json()["detail"] == "Token is paused."
    assert response.headers["WWW-Authenticate"] == "Bearer"

@pytest.mark.parametrize(
    "stored, expected",
    [
        pytest.param(5, 401, id="int"),
        pytest.param([["read"]], 401, id="nested list"),
        pytest.param({"read": True}, 401, id="object"),
        pytest.param([1, "read"], 401, id="mixed list"),
        pytest.param([], 401, id="empty list"),
        pytest.param(["read"], 200, id="list of strings"),
    ],
)
def test_scopes_column_is_trusted_only_as_a_list_of_strings(client, make_user, db, stored, expected):
    """Only a direct DB write puts anything else there; that is an invalid token, never a 500 or access."""
    email, _ = make_user()
    secret = agent_token(db, email, ["read"])
    db.execute(update(ApiToken.__table__).values(scopes=stored))
    db.commit()

    response = client.get(f"{API}/transactions/", headers=auth(secret))

    assert response.status_code == expected
    if expected == 401:
        assert response.json()["detail"] == "Invalid or revoked token."
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_missing_token_is_401(client, make_user):
    make_user()
    requests = [("get", f"{API}/transactions/", None), ("get", f"{API}/auth/me", None), ("post", f"{API}/categories/", {"name": "x"})]

    for method, path, body in requests:
        response = client.request(method.upper(), path, json=body)

        assert response.status_code == 401
        assert response.json()["detail"] == "Not authenticated."
        assert response.headers["WWW-Authenticate"] == "Bearer"

    # A header that is not a bearer credential counts as missing.
    response = client.get(f"{API}/transactions/", headers={"Authorization": "Basic dXNlcjpwYXNz"})

    assert response.status_code == 401
    assert response.json()["detail"] == "Not authenticated."


def test_agent_token_cannot_reach_tokens(client, make_user, db):
    email, _ = make_user()
    secret = agent_token(db, email, EVERY_SCOPE)

    # Without the trailing slash no route matches, so Starlette answers the
    # redirect itself before any guard runs; the guard sits on the target.
    redirect = client.get(f"{API}/tokens", headers=auth(secret), follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"] == f"http://testserver{API}/tokens/"

    response = client.get(f"{API}/tokens/", headers=auth(secret))

    assert response.status_code == 403
    assert response.json()["detail"] == "Not allowed with an agent token."

def test_guard_judges_the_routed_path_not_the_root_path(client, make_user, db):
    """Behind a reverse proxy the URL carries the root_path; the guard must see the path routing sees."""
    email, jwt = make_user()
    read_only = agent_token(db, email, ["read"])
    writer = agent_token(db, email, ["read", "write:categories"])

    with TestClient(app, root_path="/fzw", raise_server_exceptions=False) as proxied:
        me = proxied.get("/fzw/api/v1/auth/me", headers=auth(read_only))
        write = proxied.post("/fzw/api/v1/categories/", headers=auth(read_only), json={"name": "Agent attempt"})

        assert me.status_code == 403  # the NEVER prefix still counts
        assert me.json()["detail"] == "Not allowed with an agent token."
        assert write.status_code == 403
        assert write.json()["detail"] == "Token lacks scope 'write:categories'."
        # And the same tokens get what their scopes allow, as without the proxy.
        assert proxied.post("/fzw/api/v1/categories/", headers=auth(writer), json={"name": "Agent made"}).status_code == 201
        assert proxied.get("/fzw/api/v1/auth/me", headers=auth(jwt)).status_code == 200


def test_user_jwt_still_works_unchanged(client, make_user):
    email, jwt = make_user()

    me = client.get(f"{API}/auth/me", headers=auth(jwt))
    assert me.status_code == 200
    assert me.json()["email"] == email
    assert client.get(f"{API}/categories/", headers=auth(jwt)).status_code == 200
    assert client.post(f"{API}/categories/", headers=auth(jwt), json={"name": "Mine"}).status_code == 201


def test_login_ignores_a_stale_bearer_token(client):
    """The frontend attaches the stored token to every request, a new login included."""
    credentials = {"email": "stale@example.com", "password": "stale-bearer-pass-123"}
    registered = client.post(f"{API}/auth/register", json=credentials)
    assert registered.status_code == 201, registered.text

    for stale in (registered.json()["access_token"], "fzw_" + "x" * 40):
        response = client.post(f"{API}/auth/login", headers=auth(stale), json=credentials)

        assert response.status_code == 200, response.text
        assert response.json()["access_token"]


def test_auth_context_is_resolved_once_per_request(client, make_user, db, monkeypatch):
    email, _ = make_user()
    secret = agent_token(db, email, ["read"])
    seen = []
    real_verify = token_service.verify

    def counting_verify(session, candidate):
        seen.append(candidate)
        return real_verify(session, candidate)

    monkeypatch.setattr(token_service, "verify", counting_verify)

    response = client.get(f"{API}/transactions/", headers=auth(secret))

    assert response.status_code == 200
    assert seen == [secret]


def _resolve(db, secret: str) -> tuple[Request, object]:
    request = Request({"type": "http", "method": "GET", "path": "/api/v1/transactions/", "headers": []})
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=secret)
    return request, get_auth_context(request, credentials, db)


def test_auth_context_is_stored_on_request_state(client, make_user, db):
    email, jwt = make_user()
    secret = agent_token(db, email, ["read"])
    token_id = db.query(ApiToken).one().id

    agent_request, agent = _resolve(db, secret)
    user_request, user = _resolve(db, jwt)

    assert agent_request.state.auth is agent
    assert (agent.actor, agent.token_id, agent.user.email) == ("agent", token_id, email)
    assert (agent.has("read"), agent.has("write:rules")) == (True, False)

    user_request, user = _resolve(db, jwt)
    assert user_request.state.auth is user
    assert (user.actor, user.token_id, user.scopes) == ("user", None, USER_SCOPES)

def test_auth_context_itself_distrusts_scopes_that_are_not_a_list_of_strings(client, make_user, db, monkeypatch):
    """The row is re-read after verify's commit, so the context must not trust verify's check blindly."""
    email, _ = make_user()
    secret = agent_token(db, email, ["read"])
    token = db.query(ApiToken).one()
    token.scopes = 5  # swapped in memory only: no commit, so nothing is persisted
    monkeypatch.setattr(token_service, "verify", lambda session, candidate: token)

    with pytest.raises(HTTPException) as refused:
        _resolve(db, secret)

    assert refused.value.status_code == 401
    assert refused.value.detail == "Invalid or revoked token."


def test_inactive_user_with_valid_token_is_401(client, make_user, db):
    email, jwt = make_user()
    secret = agent_token(db, email, ["read"])
    user = auth_service.get_by_email(db, email)
    user.is_active = False
    db.commit()

    for credentials in (jwt, secret):
        response = client.get(f"{API}/transactions/", headers=auth(credentials))

        assert response.status_code == 401
        assert response.json()["detail"] == "User not found or inactive."


def test_agent_token_cannot_delete_account(client, make_user, db):
    email, jwt = make_user()
    secret = agent_token(db, email, EVERY_SCOPE)

    # The guard answers before the body is even read, so the password plays no part.
    response = client.request("DELETE", f"{API}/auth/me", headers=auth(secret), json={"password": "correct horse"})

    assert response.status_code == 403
    assert response.json()["detail"] == "Not allowed with an agent token."
    assert client.get(f"{API}/auth/me", headers=auth(jwt)).status_code == 200


def test_health_and_openapi_stay_public(client, make_user):
    make_user()

    for path in ("/health", "/api/openapi.json", "/api/docs"):
        assert client.get(path).status_code == 200
        assert client.get(path, headers=auth("fzw_" + "x" * 40)).status_code == 200

# ── The route table as a whole ───────────────────────────────────────────────

# Everything that may answer without a credential. Docs endpoints are read from
# the app so a moved docs URL does not have to be fixed here twice.
PUBLIC = {
    ("GET", "/health"),
    ("POST", f"{API}/auth/login"),
    ("POST", f"{API}/auth/register"),
    *(("GET", url) for url in (app.openapi_url, app.docs_url, app.redoc_url, app.swagger_ui_oauth2_redirect_url)),
}
GUARDS = {get_auth_context, scope_guard}
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}

def _operations() -> list[tuple[str, str, object]]:
    """(method, path, dependant) for every operation the app serves: own routes, included routers, schema-less ones."""
    operations = []
    for context in routing.iter_route_contexts(app.routes):
        dependant = getattr(context, "dependant", None)
        operations.extend((method, context.path, dependant) for method in sorted(context.methods or []))
    return operations

def _dependency_calls(dependant) -> set:
    """Every callable in the tree: router-level and route-level dependencies plus the endpoint's own parameters."""
    calls, stack = set(), [dependant] if dependant else []
    while stack:
        current = stack.pop()
        calls.add(current.call)
        stack.extend(current.dependencies)
    return calls

def test_every_protected_route_has_the_guard():
    """Every operation outside PUBLIC resolves get_auth_context and scope_guard somewhere in its dependencies.

    Walks the effective route table, so a router included without the guard or a
    protected route that loses it shows up here.
    """
    public = PUBLIC | {("HEAD", path) for method, path in PUBLIC if method == "GET"}
    operations = _operations()

    unguarded = [
        f"{method} {path}"
        for method, path, dependant in operations
        if (method, path) not in public and not GUARDS <= _dependency_calls(dependant)
    ]
    assert unguarded == []

    # The walk is complete: nothing the OpenAPI schema documents is missing from it.
    documented = {
        (method.upper(), path) for path, item in app.openapi()["paths"].items() for method in item if method in HTTP_METHODS
    }
    assert documented <= {(method, path) for method, path, _ in operations}
