"""Shared pieces of the undo tests: an agent whose every request carries a fresh X-Request-ID (so each request is
its own unit), the two undo routes, and reads of the audit log and the markers."""
from __future__ import annotations

import itertools

from types import SimpleNamespace

from agent_helpers import WRITE_ALL
from app.database import SessionLocal
from app.models import AuditLog
from app.services.auth_service import auth_service
from app.services.limits_service import validate_limits
from app.services.token_service import token_service
from helpers import API, auth

AUDIT = f"{API}/audit"
UNDOABLE_ACTIONS = {
    "transaction.create",
    "transaction.update",
    "transaction.categorize",
    "transaction.delete",
    "rule.create",
    "rule.update",
    "rule.delete",
    "category.create",
    "category.update",
    "category.delete",
    "budget.create",
    "budget.update",
    "budget.delete",
    "preset.create",
    "preset.update",
    "preset.delete",
}
_ids = itertools.count(1)


class FreshAgent:
    """A token whose `headers` carry a new X-Request-ID on every access: one request, one unit."""

    def __init__(self, secret: str, token, user) -> None:
        self.secret = secret
        self.token = token
        self.user = user

    @property
    def headers(self) -> dict:
        return {**auth(self.secret), "X-Request-ID": f"undo-run-{next(_ids):06d}"}


def fresh_agent(db, email: str, scopes: list[str] = WRITE_ALL, limits: dict | None = None, deleting: bool = False) -> FreshAgent:
    """Like agent_helpers.agent, but every request gets its own request id (a careless client reuses one).
    `deleting` lifts the default that refuses a DELETE (allow_delete), for the tests of undoing one."""
    user = auth_service.get_by_email(db, email)
    token, secret = token_service.create(db, user.id, "undo agent", scopes, None)
    if deleting:
        limits = {**(limits or {}), "allow_delete": True}
    if limits is not None:
        token.limits = validate_limits(limits)
        db.commit()
    return FreshAgent(secret, token, user)


def undo(client, jwt: str, entry_id: int, **kwargs):
    return client.post(f"{AUDIT}/{entry_id}/undo", headers=auth(jwt), **kwargs)


def undo_since(client, jwt: str, audit_id: int, **kwargs):
    return client.post(f"{AUDIT}/undo-since", headers=auth(jwt), json={"audit_id": audit_id}, **kwargs)


def listing(client, jwt: str, **params) -> list[dict]:
    response = client.get(f"{AUDIT}/", headers=auth(jwt), params=params)
    assert response.status_code == 200, response.text
    return response.json()


def agent_rows(db, token_id: int) -> list[AuditLog]:
    """The token's audit rows, oldest first, read fresh."""
    db.expire_all()
    return db.query(AuditLog).filter(AuditLog.api_token_id == token_id).order_by(AuditLog.id).all()


def undo_rows(db, user_id: int) -> list[AuditLog]:
    """The user's audit.undo rows, oldest first, read fresh."""
    db.expire_all()
    return db.query(AuditLog).filter(AuditLog.user_id == user_id, AuditLog.action == "audit.undo").order_by(AuditLog.id).all()


def all_rows(db, user_id: int) -> list[AuditLog]:
    db.expire_all()
    return db.query(AuditLog).filter(AuditLog.user_id == user_id).order_by(AuditLog.id).all()


def audit_count() -> int:
    with SessionLocal() as session:
        return session.query(AuditLog).count()
