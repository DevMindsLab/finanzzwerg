"""Shared helpers for the agent write tests: a token with write scopes, and its audit rows."""
from types import SimpleNamespace

from app.database import SessionLocal
from app.models import AuditLog
from app.services.auth_service import auth_service
from app.services.limits_service import validate_limits
from app.services.token_service import token_service
from helpers import auth

WRITE_ALL = ["read", "write:transactions", "write:rules", "write:categories", "write:budgets", "write:imports"]
REQUEST_ID = "agent-run-0001"


def agent(db, email: str, scopes: list[str] = WRITE_ALL, limits: dict | None = None) -> SimpleNamespace:
    """A token minted through the service (the endpoint grants only read so far), with optional limits."""
    user = auth_service.get_by_email(db, email)
    token, secret = token_service.create(db, user.id, "test agent", scopes, None)
    if limits is not None:
        token.limits = validate_limits(limits)
        db.commit()
    return SimpleNamespace(secret=secret, user=user, token=token, headers={**auth(secret), "X-Request-ID": REQUEST_ID})


def entries(db, token_id: int) -> list[AuditLog]:
    """The token's audit rows, oldest first, read fresh."""
    db.expire_all()
    return db.query(AuditLog).filter(AuditLog.api_token_id == token_id).order_by(AuditLog.id).all()


def actions(db, token_id: int) -> list[str]:
    return [entry.action for entry in entries(db, token_id)]


def audit_count() -> int:
    with SessionLocal() as session:
        return session.query(AuditLog).count()
