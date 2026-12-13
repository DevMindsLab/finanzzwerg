"""An agent update that changes nothing writes no audit row, on every update path (as the categorize paths do since
4799d6b): nothing changed, so there is nothing to record — and nothing is counted later. What the update sets in
motion is recorded still: a rule update that re-applies the rule writes the rows of the transactions that changed."""
from __future__ import annotations

import pytest

from agent_helpers import actions, agent, entries
from helpers import API, auth, create_category, list_transactions

TXNS = f"{API}/transactions"


@pytest.fixture
def db():
    from app.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _rows(client, jwt) -> dict:
    """One row of each kind, created by the user; `ids` are for the paths, `bodies` send each row's state back unchanged."""
    food = client.post(f"{API}/categories/", headers=auth(jwt), json={"name": "Food", "color": "#ff0000"}).json()
    txn = client.post(TXNS + "/", headers=auth(jwt), json={"date": "2026-01-05", "amount": "-12.50", "description": "Coffee"}).json()
    rule = client.post(f"{API}/rules/", headers=auth(jwt), json={"name": "r", "pattern": "zzz", "category_id": food["id"]}).json()
    budget = client.post(f"{API}/budgets/", headers=auth(jwt), json={"category_id": food["id"], "amount": "100.00"}).json()
    preset = client.post(f"{API}/presets/", headers=auth(jwt), json={"name": "bank", "profile": {"delimiter": ";"}}).json()
    return {
        "food": food["id"], "txn": txn["id"], "rule": rule["id"], "budget": budget["id"], "preset": preset["id"],
    }, {
        "transaction": ("PATCH", f"{TXNS}/{txn['id']}", {"date": "2026-01-05", "amount": "-12.50", "description": "Coffee", "category_id": None, "status": "uncategorized"}),
        "category": ("PATCH", f"{API}/categories/{food['id']}", {"name": "Food", "color": "#ff0000", "is_income": False}),
        "rule": ("PATCH", f"{API}/rules/{rule['id']}", {"name": "r", "pattern": "zzz", "match_type": "substring", "category_id": food["id"], "is_active": True, "priority": 0}),
        "budget": ("PUT", f"{API}/budgets/{budget['id']}", {"amount": "100.00"}),
        "preset": ("PUT", f"{API}/presets/{preset['id']}", {"name": "bank", "profile": preset["profile"]}),
    }


@pytest.mark.parametrize("kind", ["transaction", "category", "rule", "budget", "preset"])
def test_an_update_that_changes_nothing_writes_no_row_and_counts_nothing(client, make_user, db, kind):
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 1})  # one write of the day: the no-change update must not use it up
    _, updates = _rows(client, jwt)
    method, path, body = updates[kind]

    response = client.request(method, path, headers=writer.headers, json=body)

    assert response.status_code == 200, response.text
    assert actions(db, writer.token.id) == []  # nothing changed, nothing to record
    # Nothing counted either: the one write of the day is still there for a change.
    assert client.patch(f"{TXNS}/{list_transactions(client, jwt)[0]['id']}", headers=writer.headers, json={"description": "Tea"}).status_code == 200
    assert actions(db, writer.token.id) == ["transaction.update"]


def test_a_rule_update_that_changes_the_rule_but_applies_nothing_writes_the_rule_row_only(client, make_user, db):
    """The counterpart: the update itself is a change, the apply finds nothing — one rule.update row."""
    email, jwt = make_user()
    writer = agent(db, email)
    _, updates = _rows(client, jwt)
    method, path, _ = updates["rule"]

    response = client.request(method, path, headers=writer.headers, json={"priority": 5})

    assert response.status_code == 200, response.text
    assert actions(db, writer.token.id) == ["rule.update"]


def test_a_rule_update_that_changes_nothing_but_reapplies_the_rule_writes_the_transaction_rows(client, make_user, db):
    """The rule stays as it is; its apply (inbox) categorizes a manual entry that was waiting for it: the entry's row
    is written, no rule.update row, and the entry is what counts toward daily_writes."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 1})
    _, updates = _rows(client, jwt)
    method, path, body = updates["rule"]
    waiting = client.post(TXNS + "/", headers=auth(jwt), json={"date": "2026-01-06", "amount": "-1.00", "description": "pizza zzz"}).json()

    response = client.request(method, path, headers=writer.headers, json=body)

    assert response.status_code == 200, response.text
    row, = entries(db, writer.token.id)
    assert (row.action, row.resource_type, row.resource_id) == ("transaction.categorize", "transaction", str(waiting["id"]))
    assert (row.before["status"], row.after["status"], row.after["category_id"]) == ("uncategorized", "categorized", body["category_id"])
    assert [t["status"] for t in list_transactions(client, jwt) if t["id"] == waiting["id"]] == ["categorized"]
    # The apply's row is the write that counted: the day's one write is used up.
    assert client.patch(f"{TXNS}/{waiting['id']}", headers=writer.headers, json={"description": "Tea"}).status_code == 422
