"""Shared helpers for the agent write tests: a token with write scopes, and its audit rows."""
from types import SimpleNamespace

from app.database import SessionLocal
from app.models import AuditLog
from app.services.auth_service import auth_service
from app.services.limits_service import validate_limits
from app.services.token_service import token_service
from helpers import API, auth, create_category, upload_csv

WRITE_ALL = ["read", "write:transactions", "write:rules", "write:categories", "write:budgets", "write:imports"]
REQUEST_ID = "agent-run-0001"


def agent(db, email: str, scopes: list[str] = WRITE_ALL, limits: dict | None = None) -> SimpleNamespace:
    """A token minted through the service, with the scopes the endpoint grants since M2 (read and the write scopes) and optional limits."""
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


def walk_the_write_surface(client, headers: dict, jwt: str) -> None:
    """One agent request to every write endpoint an agent can reach (19; categories create twice: 20 requests),
    in the order of test_agent_act.WALK. `headers` are the agent's; `jwt` stands in for the user where a row has
    to come from one (a manual entry that waits in the inbox for the agent's rule)."""
    txns = f"{API}/transactions"

    def payload(**overrides) -> dict:
        return {"date": "2026-01-05", "amount": "-12.50", "description": "Coffee", "category_id": None, **overrides}

    food = create_category(client, jwt, "Food")
    created = client.post(f"{txns}/", headers=headers, json=payload()).json()
    assert client.patch(f"{txns}/{created['id']}", headers=headers, json={"description": "Tea"}).status_code == 200
    assert client.post(f"{txns}/{created['id']}/categorize", headers=headers, json={"category_id": food["id"]}).status_code == 200
    assert client.post(f"{txns}/bulk-categorize", headers=headers, json={"transaction_ids": [created["id"]], "category_id": food["id"]}).status_code == 200
    # A manual entry never runs the rules: "coffee" waits in the inbox for the rule the agent creates.
    waiting = client.post(f"{txns}/", headers=auth(jwt), json=payload(date="2026-01-06", description="coffee")).json()
    rule = client.post(f"{API}/rules/", headers=headers, json={"name": "coffee", "pattern": "cof", "category_id": food["id"]})
    assert rule.status_code == 201, rule.text
    drinks = client.post(f"{API}/categories/", headers=headers, json={"name": "Drinks"}).json()
    assert client.patch(
        f"{API}/rules/{rule.json()['id']}", headers=headers, params={"apply_mode": "all"}, json={"category_id": drinks["id"]}
    ).status_code == 200
    assert client.post(f"{API}/rules/apply", headers=headers).json() == {"categorized": 0}  # nothing left in the inbox
    assert client.delete(f"{API}/rules/{rule.json()['id']}", headers=headers).status_code == 204
    other = client.post(f"{API}/categories/", headers=headers, json={"name": "Spare"}).json()
    assert client.patch(f"{API}/categories/{other['id']}", headers=headers, json={"color": "#00ff00"}).status_code == 200
    budget = client.post(f"{API}/budgets/", headers=headers, json={"category_id": other["id"], "amount": "200.00"})
    assert budget.status_code == 201, budget.text
    assert client.put(f"{API}/budgets/{budget.json()['id']}", headers=headers, json={"amount": "240.00"}).status_code == 200
    assert client.delete(f"{API}/budgets/{budget.json()['id']}", headers=headers).status_code == 204
    preset = client.post(f"{API}/presets/", headers=headers, json={"name": "bank", "profile": {"delimiter": ";"}})
    assert preset.status_code == 201, preset.text
    assert client.put(f"{API}/presets/{preset.json()['id']}", headers=headers, json={"name": "sparkasse"}).status_code == 200
    assert client.delete(f"{API}/presets/{preset.json()['id']}", headers=headers).status_code == 204
    upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]], headers=headers)
    assert client.delete(f"{txns}/{waiting['id']}", headers=headers).status_code == 204
    assert client.delete(f"{API}/categories/{drinks['id']}", headers=headers).status_code == 204
