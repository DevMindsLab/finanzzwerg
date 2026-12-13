"""The limits of an agent token, enforced on its writes before anything is written (limits_service via the routers)."""
import pytest

from agent_helpers import REQUEST_ID, actions, agent, entries
from helpers import API, auth, create_category, list_transactions, upload_csv

TXNS = f"{API}/transactions"


@pytest.fixture
def db():
    from app.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _payload(**overrides) -> dict:
    return {"date": "2026-01-05", "amount": "-12.50", "description": "Coffee", "category_id": None, **overrides}


def _refused(response, detail: str) -> None:
    """The whole 422 body: the message, the code, and the request id echoed back — nothing else."""
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": detail, "code": "limit_exceeded", "request_id": REQUEST_ID}


# ── max_bulk ─────────────────────────────────────────────────────────────────


def test_bulk_categorize_refuses_more_ids_than_max_bulk_and_changes_nothing(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"max_bulk": 2})
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"], ["2026-01-06", "-13.00", "Tea"], ["2026-01-07", "-1.00", "Cake"]])
    ids = [t["id"] for t in list_transactions(client, jwt)]

    response = client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": ids, "category_id": food["id"]})

    _refused(response, "Limit 'max_bulk'.")
    assert all((t["category_id"], t["status"]) == (None, "uncategorized") for t in list_transactions(client, jwt))
    assert actions(db, writer.token.id) == []
    # At the limit itself the request goes through.
    assert client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": ids[:2], "category_id": food["id"]}).json() == {"updated": 2}
    assert actions(db, writer.token.id) == ["transaction.categorize"] * 2


# ── allow_delete ─────────────────────────────────────────────────────────────


def test_every_delete_is_refused_without_allow_delete_and_the_rows_survive(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)  # allow_delete stays at its default: false
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"]])
    txn = list_transactions(client, jwt)[0]["id"]
    rule = client.post(f"{API}/rules/", headers=auth(jwt), json={"name": "r", "pattern": "zzz", "category_id": food["id"]}).json()
    budget = client.post(f"{API}/budgets/", headers=auth(jwt), json={"category_id": food["id"], "amount": "100.00"}).json()
    preset = client.post(f"{API}/presets/", headers=auth(jwt), json={"name": "bank", "profile": {}}).json()

    for path in (f"{TXNS}/{txn}", f"{API}/categories/{food['id']}", f"{API}/rules/{rule['id']}", f"{API}/budgets/{budget['id']}", f"{API}/presets/{preset['id']}"):
        _refused(client.delete(path, headers=writer.headers), "Limit 'allow_delete'.")
    # The limit is judged before the lookup: an id that does not exist is refused the same way.
    _refused(client.delete(f"{TXNS}/999999", headers=writer.headers), "Limit 'allow_delete'.")

    assert len(list_transactions(client, jwt)) == 1
    assert food["id"] in [c["id"] for c in client.get(f"{API}/categories/", headers=auth(jwt)).json()]
    assert [r["id"] for r in client.get(f"{API}/rules/", headers=auth(jwt)).json()] == [rule["id"]]
    assert [b["id"] for b in client.get(f"{API}/budgets/", headers=auth(jwt)).json()] == [budget["id"]]
    assert [p["id"] for p in client.get(f"{API}/presets/", headers=auth(jwt)).json()] == [preset["id"]]
    assert actions(db, writer.token.id) == []


def test_delete_goes_through_with_allow_delete(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"]])
    txn = list_transactions(client, jwt)[0]["id"]

    assert client.delete(f"{TXNS}/{txn}", headers=writer.headers).status_code == 204
    assert actions(db, writer.token.id) == ["transaction.delete"]


# ── budget_max_change_pct / budget_max_change_abs ────────────────────────────


def test_budget_change_is_refused_over_the_limit_and_allowed_within(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    budget = client.post(f"{API}/budgets/", headers=auth(jwt), json={"category_id": food["id"], "amount": "1000.00"}).json()

    _refused(client.put(f"{API}/budgets/{budget['id']}", headers=writer.headers, json={"amount": "1300.00"}), "Limit 'budget_max_change_pct'. Limit 'budget_max_change_abs'.")
    assert client.get(f"{API}/budgets/", headers=auth(jwt)).json()[0]["amount"] == "1000.00"
    assert actions(db, writer.token.id) == []

    assert client.put(f"{API}/budgets/{budget['id']}", headers=writer.headers, json={"amount": "1150.00"}).status_code == 200
    assert client.put(f"{API}/budgets/{budget['id']}", headers=writer.headers, json={"amount": "1150.00"}).status_code == 200  # unchanged: always allowed
    assert actions(db, writer.token.id) == ["budget.update", "budget.update"]


def test_a_new_budget_is_held_to_the_absolute_limit_only(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    small = create_category(client, jwt, "Small")
    big = create_category(client, jwt, "Big")

    assert client.post(f"{API}/budgets/", headers=writer.headers, json={"category_id": small["id"], "amount": "200.00"}).status_code == 201
    _refused(
        client.post(f"{API}/budgets/", headers=writer.headers, json={"category_id": big["id"], "amount": "200.01"}),
        "Limit 'budget_max_change_abs'.",
    )
    assert client.get(f"{API}/budgets/", headers=auth(jwt)).json()[0]["category"]["id"] == small["id"]
    assert actions(db, writer.token.id) == ["budget.create"]


# ── daily_writes ─────────────────────────────────────────────────────────────


def test_daily_writes_run_out_after_the_limit(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email, limits={"daily_writes": 3})

    for name in ("One", "Two", "Three"):
        assert client.post(f"{API}/categories/", headers=writer.headers, json={"name": name}).status_code == 201
    _refused(client.post(f"{API}/categories/", headers=writer.headers, json={"name": "Four"}), "Limit 'daily_writes'.")

    assert "Four" not in [c["name"] for c in client.get(f"{API}/categories/", headers=writer.headers).json()]
    assert actions(db, writer.token.id) == ["category.create"] * 3


def test_bulk_categorize_counts_one_row_per_transaction(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 2})
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"], ["2026-01-06", "-13.00", "Tea"], ["2026-01-07", "-1.00", "Cake"]])
    ids = [t["id"] for t in list_transactions(client, jwt)]

    _refused(client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": ids, "category_id": food["id"]}), "Limit 'daily_writes'.")
    assert all(t["category_id"] is None for t in list_transactions(client, jwt))
    assert client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": ids[:2], "category_id": food["id"]}).json() == {"updated": 2}
    assert actions(db, writer.token.id) == ["transaction.categorize"] * 2


def test_category_delete_counts_its_transactions_and_its_rules(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True, "daily_writes": 3})
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"], ["2026-01-06", "-13.00", "Tea"]])
    for t in list_transactions(client, jwt):
        client.post(f"{TXNS}/{t['id']}/categorize", headers=auth(jwt), json={"category_id": food["id"]})
    rule = client.post(f"{API}/rules/", headers=auth(jwt), json={"name": "r", "pattern": "zzz", "category_id": food["id"]}).json()

    # The category, its two transactions and its rule: four rows against a budget of three.
    _refused(client.delete(f"{API}/categories/{food['id']}", headers=writer.headers), "Limit 'daily_writes'.")

    assert food["id"] in [c["id"] for c in client.get(f"{API}/categories/", headers=auth(jwt)).json()]
    assert all(t["category_id"] == food["id"] for t in list_transactions(client, jwt))
    assert [r["id"] for r in client.get(f"{API}/rules/", headers=auth(jwt)).json()] == [rule["id"]]
    assert actions(db, writer.token.id) == []


def test_rule_create_counts_the_transactions_its_apply_will_change(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 2})
    food = create_category(client, jwt, "Food")
    for day in ("05", "06"):
        client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(date=f"2026-01-{day}", description="coffee"))  # never run through the rules

    # The rule plus the two transactions its apply would change: three rows against a budget of two.
    _refused(client.post(f"{API}/rules/", headers=writer.headers, json={"name": "coffee", "pattern": "cof", "category_id": food["id"]}), "Limit 'daily_writes'.")

    assert client.get(f"{API}/rules/", headers=auth(jwt)).json() == []
    assert all(t["status"] == "uncategorized" for t in list_transactions(client, jwt))
    assert actions(db, writer.token.id) == []
    assert entries(db, writer.token.id) == []
