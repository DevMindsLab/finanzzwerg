"""Pausing an agent token: the secret stops working at once, the owner resumes it, each change is audited exactly once."""
from datetime import datetime

from sqlalchemy import event

import pytest

from app.api.deps import USER_SCOPES, AuthContext
from app.database import SessionLocal, engine
from app.models import ApiToken, AuditLog, User
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service
from app.services.token_service import token_service
from helpers import auth

API = "/api/v1"
PASSWORD = "test-password-123"  # what conftest's make_user registers with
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


@pytest.fixture
def before_update_write():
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


def create(client, jwt, **overrides):
    payload = {"name": "cli", "scopes": ["read"], "expires_in_days": None, "password": PASSWORD, **overrides}
    return client.post(f"{API}/tokens/", headers=auth(jwt), json=payload)


def listed(client, jwt) -> list[dict]:
    response = client.get(f"{API}/tokens/", headers=auth(jwt))
    assert response.status_code == 200, response.text
    return response.json()


def create_token(client, jwt, **overrides) -> tuple[int, str]:
    """A fresh token: its id and its secret."""
    response = create(client, jwt, **overrides)
    assert response.status_code == 201, response.text
    return response.json()["id"], response.json()["token"]


def pause(client, jwt, token_id, headers=None):
    return client.post(f"{API}/tokens/{token_id}/pause", headers={**auth(jwt), **(headers or {})})


def resume(client, jwt, token_id, headers=None):
    return client.post(f"{API}/tokens/{token_id}/resume", headers={**auth(jwt), **(headers or {})})


def entries(db, action: str) -> list[AuditLog]:
    return db.query(AuditLog).filter(AuditLog.action == action).order_by(AuditLog.id).all()


def test_paused_token_answers_401_on_every_request(client, make_user):
    _, jwt = make_user()
    token_id, secret = create_token(client, jwt)
    assert client.get(f"{API}/transactions/", headers=auth(secret)).status_code == 200

    response = pause(client, jwt, token_id)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == token_id
    assert response.json()["paused_at"] is not None
    refused = client.get(f"{API}/transactions/", headers=auth(secret))
    assert refused.status_code == 401
    assert refused.json() == {"detail": "Token is paused."}
    assert refused.headers["WWW-Authenticate"] == "Bearer"


def test_resume_lets_the_secret_work_again(client, make_user):
    _, jwt = make_user()
    token_id, secret = create_token(client, jwt)
    assert pause(client, jwt, token_id).status_code == 200
    assert client.get(f"{API}/transactions/", headers=auth(secret)).status_code == 401

    response = resume(client, jwt, token_id)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == token_id
    assert response.json()["paused_at"] is None
    assert client.get(f"{API}/transactions/", headers=auth(secret)).status_code == 200


def test_repeated_pause_or_resume_changes_nothing_and_audits_once(client, make_user, db):
    _, jwt = make_user()
    token_id, _ = create_token(client, jwt)

    first = pause(client, jwt, token_id)
    again = pause(client, jwt, token_id)

    assert (first.status_code, again.status_code) == (200, 200), again.text
    assert again.json()["paused_at"] == first.json()["paused_at"]
    assert [entry.action for entry in db.query(AuditLog).order_by(AuditLog.id).all()] == ["token.create", "token.pause"]

    first_resume = resume(client, jwt, token_id)
    again_resume = resume(client, jwt, token_id)

    assert (first_resume.status_code, again_resume.status_code) == (200, 200), again_resume.text
    assert again_resume.json()["paused_at"] is None
    assert [entry.action for entry in db.query(AuditLog).order_by(AuditLog.id).all()] == [
        "token.create", "token.pause", "token.resume",
    ]


@pytest.mark.parametrize("call", [pause, resume], ids=["pause", "resume"])
def test_pause_and_resume_answer_404_for_foreign_or_unknown_tokens(client, make_user, call):
    _, jwt = make_user()
    _, stranger = make_user()
    token_id, _ = create_token(client, jwt)

    for who, which in ((stranger, token_id), (jwt, 999999)):
        response = call(client, who, which)

        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Token not found."
    assert listed(client, jwt)[0]["paused_at"] is None


def test_paused_at_is_in_the_listing_and_null_on_a_fresh_token(client, make_user):
    _, jwt = make_user()
    token_id, _ = create_token(client, jwt)
    assert listed(client, jwt)[0]["paused_at"] is None

    paused_at = pause(client, jwt, token_id).json()["paused_at"]

    assert listed(client, jwt)[0]["paused_at"] == paused_at
    resume(client, jwt, token_id)
    assert listed(client, jwt)[0]["paused_at"] is None


def test_pause_and_resume_write_the_audit_entry(client, make_user, db):
    email, jwt = make_user()
    token_id, _ = create_token(client, jwt, name="cli")

    paused = pause(client, jwt, token_id, headers={"X-Request-ID": "req-pause-0001"})
    resumed = resume(client, jwt, token_id, headers={"X-Request-ID": "req-resume-001"})

    assert (paused.status_code, resumed.status_code) == (200, 200), resumed.text
    pause_entry = entries(db, "token.pause")
    resume_entry = entries(db, "token.resume")
    assert len(pause_entry) == len(resume_entry) == 1
    pause_entry, resume_entry = pause_entry[0], resume_entry[0]
    user_id = auth_service.get_by_email(db, email).id
    for entry, action, request_id in (
        (pause_entry, "token.pause", "req-pause-0001"),
        (resume_entry, "token.resume", "req-resume-001"),
    ):
        assert (entry.user_id, entry.actor, entry.api_token_id) == (user_id, "user", None)
        assert (entry.action, entry.resource_type, entry.resource_id) == (action, "token", str(token_id))
        assert entry.request_id == request_id
    paused_at = paused.json()["paused_at"]
    # The listing writes UTC as "Z", the audit log as "+00:00" (as expires_at): the same instant.
    paused_at = datetime.fromisoformat(paused_at).isoformat()
    assert pause_entry.before == {"name": "cli", "scopes": ["read"], "paused_at": None}
    assert pause_entry.after == {"name": "cli", "scopes": ["read"], "paused_at": paused_at}
    assert resume_entry.before == {"name": "cli", "scopes": ["read"], "paused_at": paused_at}
    assert resume_entry.after == {"name": "cli", "scopes": ["read"], "paused_at": None}


def test_revoked_token_keeps_answering_invalid_or_revoked_when_paused(client, make_user):
    _, jwt = make_user()
    token_id, secret = create_token(client, jwt)
    assert pause(client, jwt, token_id).status_code == 200
    assert client.delete(f"{API}/tokens/{token_id}", headers=auth(jwt)).status_code == 204

    refused = client.get(f"{API}/transactions/", headers=auth(secret))

    assert refused.status_code == 401
    assert refused.json()["detail"] == "Invalid or revoked token."


def test_pausing_or_resuming_a_revoked_token_is_a_no_op(client, make_user, db):
    """Revoked is final: neither route touches the token or audits anything, both still answer 200."""
    _, jwt = make_user()
    token_id, secret = create_token(client, jwt)
    paused, _ = create_token(client, jwt, name="paused first")
    assert pause(client, jwt, paused).status_code == 200
    for which in (token_id, paused):
        assert client.delete(f"{API}/tokens/{which}", headers=auth(jwt)).status_code == 204
    audit_so_far = [entry.action for entry in db.query(AuditLog).order_by(AuditLog.id).all()]

    outcomes = [(which, call(client, jwt, which)) for which in (token_id, paused) for call in (pause, resume)]

    for which, response in outcomes:
        assert response.status_code == 200, response.text
        assert response.json()["id"] == which
        assert response.json()["revoked_at"] is not None
    # The one revoked while active stays unpaused; the one revoked while paused stays paused: nothing moved.
    assert [outcome.json()["paused_at"] is None for which, outcome in outcomes if which == token_id] == [True, True]
    assert [outcome.json()["paused_at"] is not None for which, outcome in outcomes if which == paused] == [True, True]
    assert [entry.action for entry in db.query(AuditLog).order_by(AuditLog.id).all()] == audit_so_far
    assert client.get(f"{API}/transactions/", headers=auth(secret)).status_code == 401


def test_agent_token_cannot_pause_or_resume(client, make_user, db):
    email, jwt = make_user()
    token_id, _ = create_token(client, jwt)
    _, secret = token_service.create(db, auth_service.get_by_email(db, email).id, "agent", EVERY_SCOPE, None)

    for call in (pause, resume):
        response = call(client, secret, token_id)

        assert response.status_code == 403
        assert response.json()["detail"] == "Not allowed with an agent token."
    assert listed(client, jwt)[0]["paused_at"] is None


def test_pause_and_audit_are_written_together(client, make_user, db, monkeypatch):
    """A failed audit write leaves no half-done change behind: the token is not paused, or not resumed."""
    _, jwt = make_user()
    token_id, secret = create_token(client, jwt)

    def failing_record(*args, **kwargs):
        raise RuntimeError("the audit write failed")

    monkeypatch.setattr(audit_service, "record", failing_record)

    failed_pause = pause(client, jwt, token_id)
    assert failed_pause.status_code == 500, failed_pause.text
    assert failed_pause.json()["code"] == "internal_error"
    assert listed(client, jwt)[0]["paused_at"] is None
    assert client.get(f"{API}/transactions/", headers=auth(secret)).status_code == 200
    monkeypatch.undo()
    assert pause(client, jwt, token_id).status_code == 200
    monkeypatch.setattr(audit_service, "record", failing_record)

    failed_resume = resume(client, jwt, token_id)

    assert failed_resume.status_code == 500, failed_resume.text
    assert listed(client, jwt)[0]["paused_at"] is not None
    refused = client.get(f"{API}/transactions/", headers=auth(secret))
    assert (refused.status_code, refused.json()["detail"]) == (401, "Token is paused.")
    assert [entry.action for entry in db.query(AuditLog).order_by(AuditLog.id).all()] == ["token.create", "token.pause"]


@pytest.mark.parametrize(
    "call, other_action, audit_action, ends_paused",
    [
        (pause, token_service.pause_if_active, "token.pause", True),
        (resume, token_service.resume_if_paused, "token.resume", False),
    ],
    ids=["pause", "resume"],
)
def test_concurrent_requests_audit_once(
    client, make_user, db, before_update_write, call, other_action, audit_action, ends_paused
):
    """Two requests that both saw the token as it was: only the one whose write changed it audits."""
    _, jwt = make_user()
    token_id, _ = create_token(client, jwt)
    if call is resume:
        assert pause(client, jwt, token_id).status_code == 200

    def the_other_request_gets_there_first():
        with SessionLocal() as other:  # the second request runs on its own connection
            user = other.query(User).one()
            ctx = AuthContext(user=user, actor="user", token_id=None, scopes=USER_SCOPES)
            assert other_action(other, token_id, user.id)
            audit_service.record(other, ctx, audit_action, "token", token_id, None, None, "other-request")
            other.commit()

    before_update_write(the_other_request_gets_there_first)

    response = call(client, jwt, token_id)

    assert response.status_code == 200, response.text
    found = entries(db, audit_action)
    assert [entry.request_id for entry in found] == ["other-request"]
    assert (listed(client, jwt)[0]["paused_at"] is not None) is ends_paused
