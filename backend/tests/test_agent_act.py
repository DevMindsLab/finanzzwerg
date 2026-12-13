"""Agent writes: one audit row per affected row with the state before and after, committed with the change."""
from datetime import date
from decimal import Decimal

import pytest

from agent_helpers import REQUEST_ID, actions, agent, audit_count, entries
from app.core.csv_parser import _compute_hash
from app.models.transaction import Transaction
from app.schemas.import_job import CSVProfile
from app.services.audit_service import audit_service
from app.services.transaction_service import transaction_service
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


def _state(**overrides) -> dict:
    """What an audit row captures for the manual "Coffee" row (`_payload`): every field a restore needs."""
    return {
        "date": "2026-01-05",
        "amount": "-12.50",
        "description": "Coffee",
        "category_id": None,
        "status": "uncategorized",
        "hash": _compute_hash(date(2026, 1, 5), Decimal("-12.50"), "Coffee"),
        "import_job_id": None,
        **overrides,
    }


# ── Transactions: create, update, delete ─────────────────────────────────────


def test_create_transaction_writes_one_row_with_the_new_state(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email, ["read", "write:transactions"])

    response = client.post(f"{TXNS}/", headers=writer.headers, json=_payload())

    assert response.status_code == 201, response.text
    entry, = entries(db, writer.token.id)
    assert (entry.user_id, entry.actor, entry.api_token_id) == (writer.user.id, "agent", writer.token.id)
    assert (entry.action, entry.resource_type, entry.resource_id) == ("transaction.create", "transaction", str(response.json()["id"]))
    assert entry.before is None
    assert entry.after == _state()
    assert entry.request_id == REQUEST_ID


def test_update_transaction_writes_before_and_after(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email, ["read", "write:transactions"])
    created = client.post(f"{TXNS}/", headers=writer.headers, json=_payload()).json()

    response = client.patch(f"{TXNS}/{created['id']}", headers=writer.headers, json={"description": "Tea", "amount": "-13.00"})

    assert response.status_code == 200, response.text
    entry = entries(db, writer.token.id)[-1]
    assert (entry.action, entry.resource_id) == ("transaction.update", str(created["id"]))
    assert entry.before == _state()
    assert entry.after == _state(amount="-13.00", description="Tea", hash=_compute_hash(date(2026, 1, 5), Decimal("-13.00"), "Tea"))


def test_update_that_unlinks_the_category_shows_it(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, ["read", "write:transactions"])
    food = create_category(client, jwt, "Food")
    created = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(category_id=food["id"])).json()

    response = client.patch(f"{TXNS}/{created['id']}", headers=writer.headers, json={"category_id": None, "status": "uncategorized"})

    assert response.status_code == 200, response.text
    entry = entries(db, writer.token.id)[0]
    assert (entry.before["category_id"], entry.before["status"]) == (food["id"], "categorized")
    assert (entry.after["category_id"], entry.after["status"]) == (None, "uncategorized")


def test_delete_transaction_writes_the_state_before_and_null_after(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email, ["read", "write:transactions"], limits={"allow_delete": True})
    created = client.post(f"{TXNS}/", headers=writer.headers, json=_payload()).json()

    response = client.delete(f"{TXNS}/{created['id']}", headers=writer.headers)

    assert response.status_code == 204, response.text
    assert actions(db, writer.token.id) == ["transaction.create", "transaction.delete"]
    entry = entries(db, writer.token.id)[1]
    assert (entry.action, entry.resource_id, entry.after) == ("transaction.delete", str(created["id"]), None)
    assert entry.before == _state()


def test_user_writes_leave_no_audit_row(client, make_user, db):
    email, jwt = make_user()
    agent(db, email)  # a token exists, but the user acts

    created = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()
    assert client.patch(f"{TXNS}/{created['id']}", headers=auth(jwt), json={"description": "Tea"}).status_code == 200
    assert client.delete(f"{TXNS}/{created['id']}", headers=auth(jwt)).status_code == 204

    assert audit_count() == 0


# ── Categorize: one, with a rule, in bulk ────────────────────────────────────


def test_categorize_writes_the_change_and_the_rule_under_one_request_id(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"], ["2026-01-06", "-13.00", "coffee beans"]])
    txn = list_transactions(client, jwt)[0]

    response = client.post(
        f"{TXNS}/{txn['id']}/categorize", headers=writer.headers, json={"category_id": food["id"], "create_rule": True, "rule_pattern": "cof"}
    )

    assert response.status_code == 200, response.text
    assert actions(db, writer.token.id) == ["transaction.categorize", "rule.create"]
    first, second = entries(db, writer.token.id)
    assert (first.resource_type, first.resource_id) == ("transaction", str(txn["id"]))
    assert (first.before["category_id"], first.before["status"]) == (None, "uncategorized")
    assert (first.after["category_id"], first.after["status"]) == (food["id"], "categorized")
    assert (second.resource_type, second.before) == ("rule", None)
    assert second.after == {
        "name": "Auto: cof", "pattern": "cof", "match_type": "substring", "category_id": food["id"], "is_active": True, "priority": 0,
    }
    assert {first.request_id, second.request_id} == {REQUEST_ID}


def test_bulk_categorize_writes_one_row_per_transaction(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"], ["2026-01-06", "-13.00", "Tea"], ["2026-01-07", "-1.00", "Other"]])
    target = sorted(t["id"] for t in list_transactions(client, jwt))[:2]

    response = client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": target, "category_id": food["id"]})

    assert response.json() == {"updated": 2}
    rows = entries(db, writer.token.id)
    assert [(r.action, r.resource_id) for r in rows] == [("transaction.categorize", str(i)) for i in target]
    assert all((r.before["category_id"], r.after["category_id"], r.after["status"]) == (None, food["id"], "categorized") for r in rows)


def test_categorizing_to_the_state_the_transaction_already_has_writes_no_row(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 1})
    food = create_category(client, jwt, "Food")
    drinks = create_category(client, jwt, "Drinks")
    txn = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()
    client.post(f"{TXNS}/{txn['id']}/categorize", headers=auth(jwt), json={"category_id": food["id"]})

    assert client.post(f"{TXNS}/{txn['id']}/categorize", headers=writer.headers, json={"category_id": food["id"]}).status_code == 200
    assert actions(db, writer.token.id) == []  # nothing changed, nothing to record — and nothing counted

    assert client.post(f"{TXNS}/{txn['id']}/categorize", headers=writer.headers, json={"category_id": drinks["id"]}).status_code == 200
    assert actions(db, writer.token.id) == ["transaction.categorize"]


def test_bulk_categorize_writes_rows_only_for_the_transactions_that_change(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"], ["2026-01-06", "-13.00", "Tea"], ["2026-01-07", "-1.00", "Cake"]])
    by_description = {t["description"]: t for t in list_transactions(client, jwt)}
    for name in ("Coffee", "Tea"):
        client.post(f"{TXNS}/{by_description[name]['id']}/categorize", headers=auth(jwt), json={"category_id": food["id"]})
    ids = [t["id"] for t in list_transactions(client, jwt)]

    response = client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": ids, "category_id": food["id"]})

    assert response.json() == {"updated": 3}  # the update itself still touches every id, as for a user
    rows = entries(db, writer.token.id)
    assert [(r.action, r.resource_id) for r in rows] == [("transaction.categorize", str(by_description["Cake"]["id"]))]


# ── Rules: create, update, apply, delete — and the transactions they change ──


def _rule(client, token: str, category_id: int, pattern: str = "zzz") -> dict:
    r = client.post(f"{API}/rules/", headers=auth(token), json={"name": "rule", "pattern": pattern, "category_id": category_id})
    assert r.status_code == 201, r.text
    return r.json()


def test_rule_create_audits_the_rule_and_every_transaction_the_apply_changes(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "coffee"], ["2026-01-06", "-13.00", "coffee beans"], ["2026-01-07", "-1.00", "bakery"]])

    response = client.post(f"{API}/rules/", headers=writer.headers, json={"name": "coffee", "pattern": "cof", "category_id": food["id"]})

    assert response.status_code == 201, response.text
    rows = entries(db, writer.token.id)
    assert [(r.action, r.resource_type) for r in rows] == [
        ("rule.create", "rule"), ("transaction.categorize", "transaction"), ("transaction.categorize", "transaction"),
    ]
    assert rows[0].resource_id == str(response.json()["id"])
    assert rows[0].after == {
        "name": "coffee", "pattern": "cof", "match_type": "substring", "category_id": food["id"], "is_active": True, "priority": 0,
    }
    by_description = {t["description"]: str(t["id"]) for t in list_transactions(client, jwt)}
    assert {r.resource_id for r in rows[1:]} == {by_description["coffee"], by_description["coffee beans"]}
    assert all((r.before["status"], r.after["category_id"], r.after["status"]) == ("uncategorized", food["id"], "categorized") for r in rows[1:])


def test_rule_create_that_changes_nothing_audits_the_rule_only(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "bakery"]])

    assert client.post(f"{API}/rules/", headers=writer.headers, json={"name": "r", "pattern": "cof", "category_id": food["id"]}).status_code == 201

    assert actions(db, writer.token.id) == ["rule.create"]


def test_rule_update_audits_the_rule_and_the_reapply_in_all_mode(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    drinks = create_category(client, jwt, "Drinks")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "coffee"]])
    txn = list_transactions(client, jwt)[0]
    rule = _rule(client, jwt, food["id"])
    client.post(f"{TXNS}/{txn['id']}/categorize", headers=auth(jwt), json={"category_id": food["id"]})

    response = client.patch(
        f"{API}/rules/{rule['id']}", headers=writer.headers, params={"apply_mode": "all"}, json={"pattern": "cof", "category_id": drinks["id"]}
    )

    assert response.status_code == 200, response.text
    rows = entries(db, writer.token.id)
    assert [(r.action, r.resource_id) for r in rows] == [("rule.update", str(rule["id"])), ("transaction.categorize", str(txn["id"]))]
    assert (rows[0].before["pattern"], rows[0].before["category_id"]) == ("zzz", food["id"])
    assert (rows[0].after["pattern"], rows[0].after["category_id"]) == ("cof", drinks["id"])
    assert (rows[1].before["category_id"], rows[1].before["status"]) == (food["id"], "categorized")  # a manual category, overwritten
    assert (rows[1].after["category_id"], rows[1].after["status"]) == (drinks["id"], "categorized")


def test_rules_apply_audits_the_transactions_it_changes(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    _rule(client, jwt, food["id"], pattern="cof")
    # A manual entry never runs the rules, so it waits in the inbox for the apply.
    waiting = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(description="coffee")).json()["id"]
    client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(date="2026-01-06", description="bakery"))

    response = client.post(f"{API}/rules/apply", headers=writer.headers)

    assert response.json() == {"categorized": 1}
    rows = entries(db, writer.token.id)
    assert [(r.action, r.resource_id) for r in rows] == [("transaction.categorize", str(waiting))]


def test_rule_delete_audits_the_state_before(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")
    rule = _rule(client, jwt, food["id"])

    assert client.delete(f"{API}/rules/{rule['id']}", headers=writer.headers).status_code == 204

    entry, = entries(db, writer.token.id)
    assert (entry.action, entry.resource_type, entry.resource_id, entry.after) == ("rule.delete", "rule", str(rule["id"]), None)
    assert entry.before == {
        "name": "rule", "pattern": "zzz", "match_type": "substring", "category_id": food["id"], "is_active": True, "priority": 0,
    }


# ── Categories, with the fan-out of a delete ─────────────────────────────────


def test_category_create_update_delete_are_audited(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email, limits={"allow_delete": True})

    created = client.post(f"{API}/categories/", headers=writer.headers, json={"name": "Food", "color": "#ff0000"})
    assert created.status_code == 201, created.text
    assert client.patch(f"{API}/categories/{created.json()['id']}", headers=writer.headers, json={"name": "Renamed", "is_income": True}).status_code == 200
    assert client.delete(f"{API}/categories/{created.json()['id']}", headers=writer.headers).status_code == 204

    first, second, third = entries(db, writer.token.id)
    assert [r.action for r in (first, second, third)] == ["category.create", "category.update", "category.delete"]
    assert (first.before, first.after) == (None, {"name": "Food", "color": "#ff0000", "icon": None, "is_income": False, "is_default": False})
    assert (second.before, second.after) == (
        first.after,
        {"name": "Renamed", "color": "#ff0000", "icon": None, "is_income": True, "is_default": False},
    )
    assert (third.before, third.after) == (second.after, None)


def test_category_delete_audits_its_transactions_and_its_rules_too(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")
    keep = create_category(client, jwt, "Keep")
    upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"], ["2026-01-06", "-13.00", "Tea"], ["2026-01-07", "-1.00", "Cake"]])
    by_description = {t["description"]: t for t in list_transactions(client, jwt)}
    client.post(f"{TXNS}/{by_description['Coffee']['id']}/categorize", headers=auth(jwt), json={"category_id": food["id"]})
    client.post(f"{TXNS}/{by_description['Tea']['id']}/categorize", headers=auth(jwt), json={"category_id": food["id"]})
    client.patch(f"{TXNS}/{by_description['Tea']['id']}", headers=auth(jwt), json={"status": "ignored"})  # keeps its status, loses the link
    rules = [_rule(client, jwt, food["id"], pattern="cof"), _rule(client, jwt, food["id"], pattern="tea")]
    budget = client.post(f"{API}/budgets/", headers=auth(jwt), json={"category_id": food["id"], "amount": "100.00"}).json()

    response = client.delete(f"{API}/categories/{food['id']}", headers=writer.headers)

    assert response.status_code == 204, response.text
    rows = entries(db, writer.token.id)
    assert [r.action for r in rows] == [
        "category.delete", "transaction.update", "transaction.update", "rule.delete", "rule.delete", "budget.delete",
    ]
    assert (rows[0].resource_type, rows[0].resource_id, rows[0].after) == ("category", str(food["id"]), None)
    assert rows[0].before == {"name": "Food", "color": "#6b7280", "icon": None, "is_income": False, "is_default": False}
    unlinked = {r.resource_id: (r.before, r.after) for r in rows[1:3]}
    coffee, tea = (str(by_description[name]["id"]) for name in ("Coffee", "Tea"))
    assert set(unlinked) == {coffee, tea}
    assert (unlinked[coffee][0]["category_id"], unlinked[coffee][0]["status"]) == (food["id"], "categorized")
    assert (unlinked[coffee][1]["category_id"], unlinked[coffee][1]["status"]) == (None, "uncategorized")  # back in the inbox
    assert (unlinked[tea][0]["status"], unlinked[tea][1]["category_id"], unlinked[tea][1]["status"]) == ("ignored", None, "ignored")
    assert {r.resource_id for r in rows[3:]} == {str(rule["id"]) for rule in rules}
    assert all(r.before == {"name": "rule", "pattern": p, "match_type": "substring", "category_id": food["id"], "is_active": True, "priority": 0} for r, p in zip(rows[3:5], ("cof", "tea")))
    # The budget the category's cascade removes has its own row, so an undo can bring it back.
    assert (rows[5].resource_type, rows[5].resource_id, rows[5].before, rows[5].after) == ("budget", str(budget["id"]), {"amount": "100.00", "category_id": food["id"]}, None)
    assert {r.request_id for r in rows} == {REQUEST_ID}
    # What the fan-out describes is what happened.
    after = {t["description"]: (t["category_id"], t["status"]) for t in list_transactions(client, jwt)}
    assert after == {"Coffee": (None, "uncategorized"), "Tea": (None, "ignored"), "Cake": (None, "uncategorized")}
    names = [c["name"] for c in client.get(f"{API}/categories/", headers=auth(jwt)).json()]
    assert "Food" not in names and "Keep" in names
    assert client.get(f"{API}/rules/", headers=auth(jwt)).json() == []
    assert client.get(f"{API}/budgets/", headers=auth(jwt)).json() == []


# ── Budgets ─────────────────────────────────────────────────────────────────


def test_budget_create_update_delete_are_audited(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")

    created = client.post(f"{API}/budgets/", headers=writer.headers, json={"category_id": food["id"], "amount": "200.00"})
    assert created.status_code == 201, created.text
    budget_id = created.json()["id"]
    assert client.put(f"{API}/budgets/{budget_id}", headers=writer.headers, json={"amount": "240.00"}).status_code == 200
    assert client.delete(f"{API}/budgets/{budget_id}", headers=writer.headers).status_code == 204

    first, second, third = entries(db, writer.token.id)
    assert [r.action for r in (first, second, third)] == ["budget.create", "budget.update", "budget.delete"]
    assert [r.resource_id for r in (first, second, third)] == [str(budget_id)] * 3
    assert (first.before, first.after) == (None, {"amount": "200.00", "category_id": food["id"]})
    assert (second.before, second.after) == ({"amount": "200.00", "category_id": food["id"]}, {"amount": "240.00", "category_id": food["id"]})
    assert (third.before, third.after) == (second.after, None)


# ── Presets ─────────────────────────────────────────────────────────────────


def test_preset_create_update_delete_are_audited(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email, limits={"allow_delete": True})

    created = client.post(f"{API}/presets/", headers=writer.headers, json={"name": "bank", "profile": {"delimiter": ";"}})
    assert created.status_code == 201, created.text
    assert client.put(f"{API}/presets/{created.json()['id']}", headers=writer.headers, json={"name": "sparkasse"}).status_code == 200
    assert client.delete(f"{API}/presets/{created.json()['id']}", headers=writer.headers).status_code == 204

    first, second, third = entries(db, writer.token.id)
    assert [r.action for r in (first, second, third)] == ["preset.create", "preset.update", "preset.delete"]
    profile = created.json()["profile"]  # the stored profile, as the API returns it
    assert (first.before, first.after) == (None, {"name": "bank", "profile": profile, "is_default": False})
    assert (second.before, second.after) == (
        {"name": "bank", "profile": profile, "is_default": False},
        {"name": "sparkasse", "profile": profile, "is_default": False},
    )
    assert (third.before, third.after) == (second.after, None)


def test_preset_update_that_changes_only_the_profile_is_recorded(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email)
    created = client.post(f"{API}/presets/", headers=writer.headers, json={"name": "bank", "profile": {"delimiter": ";"}}).json()

    response = client.put(f"{API}/presets/{created['id']}", headers=writer.headers, json={"profile": {"delimiter": ","}})

    assert response.status_code == 200, response.text
    created_row, updated = entries(db, writer.token.id)
    assert updated.action == "preset.update"
    assert updated.before != updated.after
    assert (updated.before["profile"]["delimiter"], updated.after["profile"]["delimiter"]) == (";", ",")
    assert updated.before["profile"] == created_row.after["profile"] == created["profile"]
    assert updated.after["profile"] == response.json()["profile"]
    assert set(updated.after["profile"]) == set(CSVProfile.model_fields)  # the whole stored profile, not a fragment


def test_category_update_that_changes_only_the_icon_is_recorded(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email)
    created = client.post(f"{API}/categories/", headers=writer.headers, json={"name": "Food"}).json()

    response = client.patch(f"{API}/categories/{created['id']}", headers=writer.headers, json={"icon": "utensils"})

    assert response.status_code == 200, response.text
    created_row, updated = entries(db, writer.token.id)
    assert updated.action == "category.update"
    assert (updated.before["icon"], updated.after["icon"]) == (None, "utensils")
    assert updated.before == created_row.after and updated.before != updated.after


def test_transaction_rows_carry_the_hash_and_the_import_job_of_an_imported_row(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, ["read", "write:transactions"])
    job = upload_csv(client, jwt, [["2026-01-05", "-12.50", "Coffee"]])
    imported = list_transactions(client, jwt)[0]
    assert imported["import_job_id"] == job["id"]
    stored_hash = db.query(Transaction).filter(Transaction.id == imported["id"]).one().hash  # not part of the API response

    response = client.patch(f"{TXNS}/{imported['id']}", headers=writer.headers, json={"description": "Tea"})

    assert response.status_code == 200, response.text
    entry = entries(db, writer.token.id)[0]
    assert (entry.before["import_job_id"], entry.before["hash"]) == (job["id"], stored_hash)
    assert entry.after["import_job_id"] == job["id"]
    assert entry.after["hash"] == stored_hash  # an imported row keeps its hash whatever is edited


# ── Imports: the start of a job ─────────────────────────────────────────────


def test_import_upload_audits_the_start_of_the_job_only(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email)

    job = upload_csv(client, writer.secret, [["2026-01-05", "-12.50", "Supermarkt"]], headers=writer.headers)

    entry, = entries(db, writer.token.id)
    assert (entry.action, entry.resource_type, entry.resource_id) == ("import.start", "import_job", str(job["id"]))
    assert (entry.before, entry.after) == (None, {"filename": "export.csv"})
    assert entry.request_id == REQUEST_ID


# ── Atomicity ───────────────────────────────────────────────────────────────


def test_a_failing_audit_write_leaves_the_data_unchanged(client, make_user, db, monkeypatch):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")
    drinks = create_category(client, jwt, "Drinks")
    txn = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()
    client.post(f"{TXNS}/{txn['id']}/categorize", headers=auth(jwt), json={"category_id": food["id"]})

    def broken(*args, **kwargs):
        raise RuntimeError("audit log unavailable")

    monkeypatch.setattr(audit_service, "record", broken)

    response = client.post(f"{TXNS}/{txn['id']}/categorize", headers=writer.headers, json={"category_id": drinks["id"], "create_rule": True, "rule_pattern": "cof"})

    assert response.status_code == 500
    assert response.json()["code"] == "internal_error"
    monkeypatch.undo()
    after = client.get(f"{TXNS}/{txn['id']}", headers=auth(jwt)).json()
    assert (after["category_id"], after["status"]) == (food["id"], "categorized")
    assert client.get(f"{API}/rules/", headers=auth(jwt)).json() == []
    assert audit_count() == 0


def test_a_failing_change_leaves_no_audit_row(client, make_user, db, monkeypatch):
    email, _ = make_user()
    writer = agent(db, email)
    real = transaction_service.create_manual

    def gone_after_flush(session, data, user_id):
        real(session, data, user_id)  # written and flushed, like a service would
        raise RuntimeError("connection lost before the commit")

    monkeypatch.setattr(transaction_service, "create_manual", gone_after_flush)

    response = client.post(f"{TXNS}/", headers=writer.headers, json=_payload())

    assert response.status_code == 500
    assert list_transactions(client, writer.secret) == []
    assert audit_count() == 0


def test_a_refused_rule_leaves_no_rule_and_no_audit_row(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")

    response = client.post(f"{API}/rules/", headers=writer.headers, json={"name": "r", "pattern": "(", "match_type": "regex", "category_id": food["id"]})

    assert response.status_code == 422
    assert client.get(f"{API}/rules/", headers=writer.headers).json() == []
    assert audit_count() == 0


# ── The whole write surface, in one walk ────────────────────────────────────

WALK = [
    ("transaction.create", "transaction"),  # POST /transactions/
    ("transaction.update", "transaction"),  # PATCH /transactions/{id}
    ("transaction.categorize", "transaction"),  # POST /transactions/{id}/categorize
    # POST /transactions/bulk-categorize on a row already in that category: no row
    ("rule.create", "rule"),  # POST /rules/ — its apply catches the manual "coffee" entry
    ("transaction.categorize", "transaction"),
    ("category.create", "category"),  # POST /categories/ (Drinks)
    ("rule.update", "rule"),  # PATCH /rules/{id} with apply_mode=all: moves "coffee" to Drinks
    ("transaction.categorize", "transaction"),
    ("rule.delete", "rule"),  # DELETE /rules/{id}
    ("category.create", "category"),  # POST /categories/ (Other)
    ("category.update", "category"),  # PATCH /categories/{id}
    ("budget.create", "budget"),
    ("budget.update", "budget"),
    ("budget.delete", "budget"),
    ("preset.create", "preset"),
    ("preset.update", "preset"),
    ("preset.delete", "preset"),
    ("import.start", "import_job"),  # POST /imports/upload
    ("transaction.delete", "transaction"),
    ("category.delete", "category"),  # Drinks, by now without transactions or rules
]


def test_every_write_endpoint_of_an_agent_leaves_its_audit_action(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")
    created = client.post(f"{TXNS}/", headers=writer.headers, json=_payload()).json()
    assert client.patch(f"{TXNS}/{created['id']}", headers=writer.headers, json={"description": "Tea"}).status_code == 200
    assert client.post(f"{TXNS}/{created['id']}/categorize", headers=writer.headers, json={"category_id": food["id"]}).status_code == 200
    assert client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": [created["id"]], "category_id": food["id"]}).status_code == 200
    # A manual entry never runs the rules: "coffee" waits in the inbox for the rule the agent creates.
    waiting = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(date="2026-01-06", description="coffee")).json()
    rule = client.post(f"{API}/rules/", headers=writer.headers, json={"name": "coffee", "pattern": "cof", "category_id": food["id"]})
    assert rule.status_code == 201, rule.text
    drinks = client.post(f"{API}/categories/", headers=writer.headers, json={"name": "Drinks"}).json()
    assert client.patch(f"{API}/rules/{rule.json()['id']}", headers=writer.headers, params={"apply_mode": "all"}, json={"category_id": drinks["id"]}).status_code == 200
    assert client.post(f"{API}/rules/apply", headers=writer.headers).json() == {"categorized": 0}  # nothing left in the inbox
    assert client.delete(f"{API}/rules/{rule.json()['id']}", headers=writer.headers).status_code == 204
    other = client.post(f"{API}/categories/", headers=writer.headers, json={"name": "Spare"}).json()
    assert client.patch(f"{API}/categories/{other['id']}", headers=writer.headers, json={"color": "#00ff00"}).status_code == 200
    budget = client.post(f"{API}/budgets/", headers=writer.headers, json={"category_id": other["id"], "amount": "200.00"})
    assert budget.status_code == 201, budget.text
    assert client.put(f"{API}/budgets/{budget.json()['id']}", headers=writer.headers, json={"amount": "240.00"}).status_code == 200
    assert client.delete(f"{API}/budgets/{budget.json()['id']}", headers=writer.headers).status_code == 204
    preset = client.post(f"{API}/presets/", headers=writer.headers, json={"name": "bank", "profile": {"delimiter": ";"}})
    assert preset.status_code == 201, preset.text
    assert client.put(f"{API}/presets/{preset.json()['id']}", headers=writer.headers, json={"name": "sparkasse"}).status_code == 200
    assert client.delete(f"{API}/presets/{preset.json()['id']}", headers=writer.headers).status_code == 204
    upload_csv(client, writer.secret, [["2026-01-07", "-1.00", "Supermarkt"]], headers=writer.headers)
    assert client.delete(f"{TXNS}/{waiting['id']}", headers=writer.headers).status_code == 204
    assert client.delete(f"{API}/categories/{drinks['id']}", headers=writer.headers).status_code == 204

    rows = entries(db, writer.token.id)
    assert [(r.action, r.resource_type) for r in rows] == WALK
    assert all(r.request_id == REQUEST_ID for r in rows)
