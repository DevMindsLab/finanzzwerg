"""Undo for what an agent token did: one request is one unit, undone as a whole, atomically, with a conflict when a
row is no longer in the state the action left it in; every undone unit gets an audit.undo row and its markers."""
from __future__ import annotations

import threading
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import String, event, insert, select, update

from agent_helpers import REQUEST_ID, agent
from app.database import SessionLocal, engine
from app.models import AuditLog, Budget, Category, CSVPreset, ImportJob, Rule, Transaction
from app.services import agent_writes
from helpers import API, auth, create_category, upload_csv
from conftest import PASSWORD
from lock_helpers import TIMEOUT, a_held_after_its_count, is_lock, request_in_thread, wait_for_lock_waiters
from undo_helpers import UNDOABLE_ACTIONS, all_rows, agent_rows, anchor_read, fresh_agent, held_after, listing, undo, undo_rows, undo_since

TXNS = f"{API}/transactions"
RULES = f"{API}/rules"
CATEGORIES = f"{API}/categories"
BUDGETS = f"{API}/budgets"
PRESETS = f"{API}/presets"


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _payload(**overrides) -> dict:
    return {"date": "2026-01-05", "amount": "-12.50", "description": "Coffee", "category_id": None, **overrides}


def manual(client, jwt: str, **overrides) -> dict:
    response = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(**overrides))
    assert response.status_code == 201, response.text
    return response.json()


def txn_row(db, txn_id: int) -> Transaction:
    db.expire_all()
    return db.get(Transaction, txn_id)


def entry_by_action(db, token_id: int, action: str) -> AuditLog:
    matches = [row for row in agent_rows(db, token_id) if row.action == action]
    assert len(matches) == 1, matches
    return matches[0]


def categorized_pair(client, jwt, db, writer, description="Coffee"):
    """A manual row in the inbox that the agent then categorizes into a fresh category; (txn, category, entry)."""
    txn = manual(client, jwt, description=description)
    food = create_category(client, jwt, "Kiosk")
    assert client.post(f"{TXNS}/{txn['id']}/categorize", headers=writer.headers, json={"category_id": food["id"]}).status_code == 200
    return txn, food, entry_by_action(db, writer.token.id, "transaction.categorize")


# ── The unit ──────────────────────────────────────────────────────────────────


def test_unit_rows_share_created_at(client, make_user, db):
    """One agent request writes its rows in one transaction, and now() is that transaction's time: the rows of one
    request carry the same created_at to the microsecond. The probe for the contract's definition of a unit."""
    email, jwt = make_user()
    writer = agent(db, email)
    for day in ("2026-01-05", "2026-01-06", "2026-01-07"):
        manual(client, jwt, date=day, description=f"coffee {day}")
    food = create_category(client, jwt, "Kiosk")

    response = client.post(f"{RULES}/", headers=writer.headers, json={"name": "coffee", "pattern": "coffee", "category_id": food["id"]})

    assert response.status_code == 201, response.text
    rows = agent_rows(db, writer.token.id)
    assert [row.action for row in rows] == ["rule.create", "transaction.categorize", "transaction.categorize", "transaction.categorize"]
    stamps = {row.created_at for row in rows}
    assert len(stamps) == 1, stamps
    stored = db.execute(select(AuditLog.created_at).where(AuditLog.api_token_id == writer.token.id)).scalars().all()
    assert len(set(stored)) == 1 and stored == [rows[0].created_at] * 4
    # The same instant to the microsecond as the database stores it (its text form drops trailing zeros).
    text_form = db.execute(select(AuditLog.created_at.cast(String)).where(AuditLog.api_token_id == writer.token.id)).scalars().all()
    assert len(set(text_form)) == 1 and len(text_form[0].split(".")[1].split("+")[0]) >= 5
    assert [row.request_id for row in rows] == [REQUEST_ID] * 4


def test_a_reused_request_id_does_not_glue_two_requests(client, make_user, db):
    """Two requests of one token with the same X-Request-ID are two units: their rows have different created_at."""
    email, jwt = make_user()
    writer = agent(db, email)  # every request carries the same X-Request-ID
    txn = manual(client, jwt)
    assert client.patch(f"{TXNS}/{txn['id']}", headers=writer.headers, json={"description": "Tea"}).status_code == 200
    assert client.patch(f"{TXNS}/{txn['id']}", headers=writer.headers, json={"description": "Cake"}).status_code == 200

    first, second = agent_rows(db, writer.token.id)
    assert (first.action, second.action) == ("transaction.update", "transaction.update")
    assert first.request_id == second.request_id == REQUEST_ID
    assert first.created_at != second.created_at


# ── POST /audit/{id}/undo ─────────────────────────────────────────────────────


def test_undo_restores_previous_category(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)

    response = undo(client, jwt, entry.id)

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 1, "skipped": 0}
    row = txn_row(db, txn["id"])
    assert (row.category_id, row.status.value) == (None, "uncategorized")
    served = client.get(f"{TXNS}/{txn['id']}", headers=auth(jwt)).json()
    assert (served["category_id"], served["status"]) == (None, "uncategorized")
    # The audit row of the undo, and the markers on the undone row.
    marked, = undo_rows(db, writer.user.id)
    assert (marked.actor, marked.api_token_id, marked.action, marked.resource_type) == ("user", None, "audit.undo", "audit")
    assert (marked.resource_id, marked.before, marked.after) == (str(entry.id), None, {"undone_entry_ids": [entry.id]})
    assert marked.request_id == response.headers["X-Request-ID"]
    undone, = [r for r in agent_rows(db, writer.token.id)]
    assert undone.undone_at is not None and undone.undone_by_entry_id == marked.id
    assert marked.undone_at is None and marked.undone_by_entry_id is None
    # The original row stays counted: the undo writes no agent row and removes none.
    assert [r.action for r in all_rows(db, writer.user.id)] == ["transaction.categorize", "audit.undo"]

    again = undo(client, jwt, entry.id)

    assert again.status_code == 409, again.text
    assert again.json() == {"detail": "This entry was already undone.", "code": "already_undone", "request_id": again.headers["X-Request-ID"]}
    assert len(undo_rows(db, writer.user.id)) == 1


def test_undo_of_a_transaction_update_writes_back_every_captured_field(client, make_user, db):
    """before is the state: date, amount, description, category_id, status, hash, import_job_id and raw_data all come back."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn = manual(client, jwt, date="2026-01-05", amount="-12.50", description="Coffee")
    other = create_category(client, jwt, "Kiosk")
    before = txn_row(db, txn["id"])
    before_hash = before.hash

    assert client.patch(
        f"{TXNS}/{txn['id']}", headers=writer.headers,
        json={"date": "2026-02-06", "amount": "-7.00", "description": "Tea", "category_id": other["id"], "status": "ignored"},
    ).status_code == 200
    entry = entry_by_action(db, writer.token.id, "transaction.update")
    assert entry.before["hash"] == before_hash and entry.after["hash"] != before_hash

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    row = txn_row(db, txn["id"])
    assert (row.date.isoformat(), str(row.amount), row.description, row.category_id, row.status.value) == (
        "2026-01-05", "-12.50", "Coffee", None, "uncategorized",
    )
    assert row.hash == before_hash and row.import_job_id is None
    assert agent_writes.capture_transaction(row) == entry.before


def test_undo_conflict_when_the_row_changed_since(client, make_user, db):
    """The user edits the transaction after the agent: the row is no longer in the state the action left it in."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)
    assert client.patch(f"{TXNS}/{txn['id']}", headers=auth(jwt), json={"description": "Edited by the user"}).status_code == 200
    rows_before = [(r.id, r.action, r.undone_at) for r in all_rows(db, writer.user.id)]

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {entry.id} cannot be undone: the row changed since.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }
    row = txn_row(db, txn["id"])
    assert (row.category_id, row.status.value, row.description) == (food["id"], "categorized", "Edited by the user")
    assert undo_rows(db, writer.user.id) == []
    assert [(r.id, r.action, r.undone_at) for r in all_rows(db, writer.user.id)] == rows_before


def test_undo_is_atomic_when_a_later_row_conflicts(client, make_user, db):
    """One request, three transactions: the first two would restore, the third was edited by the user since.
    Nothing changes: not the first two, no marker, no audit.undo row. Rows are undone newest first, so the
    edited one (the oldest row, the lowest transaction id) is the last to be judged: two restores precede it."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    food = create_category(client, jwt, "Kiosk")
    txns = [manual(client, jwt, date=f"2026-01-0{i}", description=f"coffee {i}") for i in (5, 6, 7)]
    ids = [t["id"] for t in txns]
    response = client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": ids, "category_id": food["id"]})
    assert response.status_code == 200, response.text
    unit = [r for r in agent_rows(db, writer.token.id) if r.action == "transaction.categorize"]
    assert [r.resource_id for r in unit] == [str(i) for i in ids]
    assert client.patch(f"{TXNS}/{ids[0]}", headers=auth(jwt), json={"description": "Edited"}).status_code == 200
    rows_before = [(r.id, r.action, r.undone_at) for r in all_rows(db, writer.user.id)]

    response = undo(client, jwt, unit[2].id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {unit[0].id} cannot be undone: the row changed since.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }
    states = [(txn_row(db, i).category_id, txn_row(db, i).status.value) for i in ids]
    assert states == [(food["id"], "categorized")] * 3
    assert undo_rows(db, writer.user.id) == []
    assert [(r.id, r.action, r.undone_at) for r in all_rows(db, writer.user.id)] == rows_before


def test_undo_of_a_bulk_categorize_restores_each_rows_own_before(client, make_user, db):
    """A bulk over a categorized and an uncategorized row: each gets its own before back, one audit.undo row."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    kiosk = create_category(client, jwt, "Kiosk")
    food = create_category(client, jwt, "Food")
    first = manual(client, jwt, date="2026-01-05", description="one")
    second = manual(client, jwt, date="2026-01-06", description="two", category_id=food["id"])
    ignored = manual(client, jwt, date="2026-01-07", description="three")
    assert client.patch(f"{TXNS}/{ignored['id']}", headers=auth(jwt), json={"status": "ignored"}).status_code == 200

    response = client.post(
        f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": [first["id"], second["id"], ignored["id"]], "category_id": kiosk["id"]},
    )
    assert response.status_code == 200, response.text
    unit = [r for r in agent_rows(db, writer.token.id)]
    assert [r.resource_id for r in unit] == [str(first["id"]), str(second["id"]), str(ignored["id"])]

    assert undo(client, jwt, unit[1].id).json() == {"undone": 1, "skipped": 0}

    states = [(txn_row(db, t["id"]).category_id, txn_row(db, t["id"]).status.value) for t in (first, second, ignored)]
    assert states == [(None, "uncategorized"), (food["id"], "categorized"), (None, "ignored")]
    marked, = undo_rows(db, writer.user.id)
    assert marked.resource_id == str(unit[0].id)
    assert marked.after == {"undone_entry_ids": [r.id for r in unit]}
    assert [r.undone_by_entry_id for r in agent_rows(db, writer.token.id)] == [marked.id] * 3
    assert len({r.undone_at for r in agent_rows(db, writer.token.id)}) == 1


# ── create: the row goes; delete: the row comes back with its old id ─────────


def test_undo_of_a_create_deletes_the_row(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    created = client.post(f"{TXNS}/", headers=writer.headers, json=_payload()).json()
    entry = entry_by_action(db, writer.token.id, "transaction.create")

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    assert txn_row(db, created["id"]) is None
    assert client.get(f"{TXNS}/{created['id']}", headers=auth(jwt)).status_code == 404


def test_undo_of_a_create_conflicts_when_the_row_changed_since(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    created = client.post(f"{TXNS}/", headers=writer.headers, json=_payload()).json()
    entry = entry_by_action(db, writer.token.id, "transaction.create")
    assert client.patch(f"{TXNS}/{created['id']}", headers=auth(jwt), json={"description": "Edited"}).status_code == 200

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "undo_conflict"
    assert txn_row(db, created["id"]).description == "Edited"
    assert undo_rows(db, writer.user.id) == []


def test_undo_of_a_delete_reinserts_it_with_the_old_id(client, make_user, db):
    """A manual row: back with its id, its hash and its import_job_id (none), its category and its status."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    food = create_category(client, jwt, "Kiosk")
    txn = manual(client, jwt, category_id=food["id"])
    before = agent_writes.capture_transaction(txn_row(db, txn["id"]))
    assert client.delete(f"{TXNS}/{txn['id']}", headers=writer.headers).status_code == 204
    assert txn_row(db, txn["id"]) is None
    entry = entry_by_action(db, writer.token.id, "transaction.delete")

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    row = txn_row(db, txn["id"])
    assert row is not None and row.user_id == writer.user.id
    assert agent_writes.capture_transaction(row) == before
    assert (row.category_id, row.status.value) == (food["id"], "categorized")


def test_undo_of_a_delete_reinserts_an_imported_row_with_hash_import_job_and_raw_data(client, make_user, db):
    """An imported row comes back with the hash, the import job and the raw line it had, so a re-import still skips it
    and the list serves its raw line again. The capture is what the audit row carries: before names the raw line."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    job = upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])
    served = client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200, "include_raw": "true"}).json()["items"][0]
    imported = {"id": served["id"]}
    imported_row = txn_row(db, imported["id"])
    imported_hash, imported_job, imported_raw = imported_row.hash, imported_row.import_job_id, imported_row.raw_data
    assert served["import_job_id"] == job["id"] and imported_hash and imported_job == job["id"]
    assert imported_raw == {"date": "2026-01-07", "amount": "-1.00", "description": "Supermarkt"} == served["raw_data"]
    assert client.delete(f"{TXNS}/{imported['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "transaction.delete")
    assert (entry.before["hash"], entry.before["import_job_id"], entry.before["raw_data"]) == (imported_hash, job["id"], imported_raw)

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    row = txn_row(db, imported["id"])
    assert (row.id, row.hash, row.import_job_id, row.raw_data) == (imported["id"], imported_hash, job["id"], imported_raw)
    assert agent_writes.capture_transaction(row) == entry.before
    served = client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200, "include_raw": "true"}).json()["items"][0]
    assert (served["id"], served["raw_data"]) == (imported["id"], imported_raw)
    # The deduplication sees the row again.
    again = upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])
    assert (again["processed_rows"], again["duplicate_rows"]) == (0, 1)
    assert len(client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"]) == 1


def test_undo_of_a_transaction_update_writes_an_imported_rows_raw_line_back(client, make_user, db):
    """An update row's before and after carry raw_data too (no path changes it, so they are the same value): the
    write-back sets it, and the row still serves its raw line after the undo."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])
    imported = client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"][0]
    raw = txn_row(db, imported["id"]).raw_data
    assert raw == {"date": "2026-01-07", "amount": "-1.00", "description": "Supermarkt"}
    assert client.patch(f"{TXNS}/{imported['id']}", headers=writer.headers, json={"description": "Tea"}).status_code == 200
    entry = entry_by_action(db, writer.token.id, "transaction.update")
    assert (entry.before["raw_data"], entry.after["raw_data"]) == (raw, raw)

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    row = txn_row(db, imported["id"])
    assert (row.description, row.raw_data) == ("Supermarkt", raw)
    assert agent_writes.capture_transaction(row) == entry.before


def test_undo_of_a_delete_conflicts_when_the_user_imported_the_same_line_again(client, make_user, db):
    """The user imported the deleted line again after the agent's delete: a transaction with that hash exists, so the
    restore would put a visible duplicate next to it. It is refused like the other unique-constraint conflicts, naming
    the entry; the re-imported row stays and nothing of the unit changes."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])
    imported = client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"][0]
    assert client.delete(f"{TXNS}/{imported['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "transaction.delete")
    again = upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])
    reimported = client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"]
    assert len(reimported) == 1 and reimported[0]["id"] != imported["id"] and reimported[0]["import_job_id"] == again["id"]
    assert txn_row(db, reimported[0]["id"]).hash == entry.before["hash"]

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {entry.id} cannot be undone: a transaction with that hash exists.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }
    assert txn_row(db, imported["id"]) is None and txn_row(db, reimported[0]["id"]) is not None
    assert undo_rows(db, writer.user.id) == [] and agent_rows(db, writer.token.id)[0].undone_at is None
    assert len(client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"]) == 1


def test_undo_of_a_delete_conflicts_when_the_user_entered_the_same_line_by_hand(client, make_user, db):
    """The hash is what counts, not the import job: a manual row with the same date, amount and description carries the
    same hash, so the restore of the deleted row is refused the same way."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])
    imported = client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"][0]
    assert client.delete(f"{TXNS}/{imported['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "transaction.delete")
    by_hand = manual(client, jwt, date="2026-01-07", amount="-1.00", description="Supermarkt")
    assert txn_row(db, by_hand["id"]).hash == entry.before["hash"] and by_hand["id"] != imported["id"]

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == f"Entry {entry.id} cannot be undone: a transaction with that hash exists."
    assert response.json()["code"] == "undo_conflict"
    assert txn_row(db, imported["id"]) is None and txn_row(db, by_hand["id"]) is not None
    assert undo_rows(db, writer.user.id) == []


def test_an_undo_whose_rows_vanished_before_the_lock_answers_404(client, make_user, db):
    """Between its anchor read and its token lock the account is deleted, the only way a unit's rows vanish: nothing of
    the entry is left, which is the route's 404. Not an empty unit walked into (a 500)."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)
    user_id = writer.user.id

    with held_after(anchor_read, lambda: undo(client, jwt, entry.id)) as (u, _):
        # Nothing is locked yet: the deletion goes through and commits while the undo is held before its lock.
        deleted = client.request("DELETE", f"{API}/auth/me", headers=auth(jwt), json={"password": PASSWORD})
        assert deleted.status_code == 204, deleted.text

    assert u["response"].status_code == 404, u["response"].text
    assert u["response"].json() == {"detail": "Entry not found.", "code": "not_found", "request_id": u["response"].headers["X-Request-ID"]}
    assert all_rows(db, user_id) == []  # the deletion took every row, the undone one included


def test_undo_of_a_delete_conflicts_when_a_row_with_that_id_exists(client, make_user, db, monkeypatch):
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    txn = manual(client, jwt)
    assert client.delete(f"{TXNS}/{txn['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "transaction.delete")
    # A row with that id exists again (a direct insert with the old id: nothing in the API reuses an id).
    with SessionLocal() as other:
        other.execute(insert(Transaction).values(id=txn["id"], user_id=writer.user.id, date=date(2026, 1, 1), amount=Decimal("1.00"), description="back", status="uncategorized"))
        other.commit()

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "undo_conflict"
    assert txn_row(db, txn["id"]).description == "back"


def test_undo_of_a_rule_delete_reinserts_it_with_the_old_id(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    food = create_category(client, jwt, "Kiosk")
    rule = client.post(f"{RULES}/", headers=auth(jwt), json={"name": "coffee", "pattern": "cof", "match_type": "exact", "category_id": food["id"], "priority": 5}).json()
    assert client.delete(f"{RULES}/{rule['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "rule.delete")

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    row = db.get(Rule, rule["id"])
    db.refresh(row)
    assert row is not None and row.user_id == writer.user.id
    assert agent_writes.capture_rule(row) == entry.before
    assert (row.name, row.pattern, row.match_type.value, row.category_id, row.priority) == ("coffee", "cof", "exact", food["id"], 5)


def test_undo_of_a_rule_create_deletes_it_and_conflicts_when_edited(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    food = create_category(client, jwt, "Kiosk")
    rule = client.post(f"{RULES}/", headers=writer.headers, json={"name": "coffee", "pattern": "cof", "category_id": food["id"]}).json()
    entry = entry_by_action(db, writer.token.id, "rule.create")
    assert client.patch(f"{RULES}/{rule['id']}", headers=auth(jwt), json={"priority": 9}).status_code == 200

    assert undo(client, jwt, entry.id).json()["code"] == "undo_conflict"
    assert db.get(Rule, rule["id"]) is not None

    assert client.patch(f"{RULES}/{rule['id']}", headers=auth(jwt), json={"priority": 0}).status_code == 200
    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}
    db.expire_all()
    assert db.get(Rule, rule["id"]) is None


def test_undo_of_a_budget_delete_reinserts_it_with_the_old_id(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    food = create_category(client, jwt, "Kiosk")
    budget = client.post(f"{BUDGETS}/", headers=auth(jwt), json={"category_id": food["id"], "amount": "200.00"}).json()
    assert client.delete(f"{BUDGETS}/{budget['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "budget.delete")

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    db.expire_all()
    row = db.get(Budget, budget["id"])
    assert row is not None and (row.user_id, row.category_id, str(row.amount)) == (writer.user.id, food["id"], "200.00")
    assert agent_writes.capture_budget(row) == entry.before


def test_undo_of_a_budget_delete_conflicts_when_another_budget_took_the_place(client, make_user, db):
    """The unique constraint (user_id, category_id): a budget for that category exists again, so the restore conflicts."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    food = create_category(client, jwt, "Kiosk")
    budget = client.post(f"{BUDGETS}/", headers=auth(jwt), json={"category_id": food["id"], "amount": "200.00"}).json()
    assert client.delete(f"{BUDGETS}/{budget['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "budget.delete")
    other = client.post(f"{BUDGETS}/", headers=auth(jwt), json={"category_id": food["id"], "amount": "50.00"}).json()

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {entry.id} cannot be undone: a budget for that category exists.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }
    db.expire_all()
    assert db.get(Budget, budget["id"]) is None and db.get(Budget, other["id"]) is not None
    assert undo_rows(db, writer.user.id) == []


def test_undo_of_a_budget_create_deletes_it(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    food = create_category(client, jwt, "Kiosk")
    budget = client.post(f"{BUDGETS}/", headers=writer.headers, json={"category_id": food["id"], "amount": "200.00"})
    assert budget.status_code == 201, budget.text
    entry = entry_by_action(db, writer.token.id, "budget.create")

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    db.expire_all()
    assert db.get(Budget, budget.json()["id"]) is None
    assert client.get(f"{BUDGETS}/", headers=auth(jwt)).json() == []


def test_undo_of_a_preset_delete_reinserts_it_with_the_old_id(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    preset = client.post(f"{PRESETS}/", headers=auth(jwt), json={"name": "bank", "profile": {"delimiter": ";"}}).json()
    assert client.delete(f"{PRESETS}/{preset['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "preset.delete")
    assert entry.before == {"name": "bank", "profile": preset["profile"], "is_default": False}

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    db.expire_all()
    row = db.get(CSVPreset, preset["id"])
    assert row is not None and (row.user_id, row.name, row.profile, row.is_default) == (writer.user.id, "bank", preset["profile"], False)


def test_undo_of_a_preset_delete_conflicts_when_the_name_is_taken(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    preset = client.post(f"{PRESETS}/", headers=auth(jwt), json={"name": "bank", "profile": {}}).json()
    assert client.delete(f"{PRESETS}/{preset['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "preset.delete")
    other = client.post(f"{PRESETS}/", headers=auth(jwt), json={"name": "bank", "profile": {}}).json()

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {entry.id} cannot be undone: a preset of that name exists.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }

    db.expire_all()
    assert db.get(CSVPreset, preset["id"]) is None and db.get(CSVPreset, other["id"]) is not None


def test_undo_of_a_preset_create_deletes_it(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    preset = client.post(f"{PRESETS}/", headers=writer.headers, json={"name": "bank", "profile": {"delimiter": ";"}})
    assert preset.status_code == 201, preset.text
    entry = entry_by_action(db, writer.token.id, "preset.create")

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    db.expire_all()
    assert db.get(CSVPreset, preset.json()["id"]) is None


def test_undo_of_a_category_delete_reinserts_it_with_the_old_id_and_name(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    created = client.post(f"{CATEGORIES}/", headers=auth(jwt), json={"name": "Kiosk", "color": "#123456", "icon": "shop", "is_income": True}).json()
    assert client.delete(f"{CATEGORIES}/{created['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "category.delete")

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    db.expire_all()
    row = db.get(Category, created["id"])
    assert row is not None and row.user_id == writer.user.id
    assert agent_writes.capture_category(row) == entry.before == {"name": "Kiosk", "color": "#123456", "icon": "shop", "is_income": True, "is_default": False}
    served = client.get(f"{CATEGORIES}/{created['id']}", headers=auth(jwt))
    assert served.status_code == 200 and served.json()["name"] == "Kiosk"


def test_undo_of_a_category_delete_conflicts_when_the_name_is_taken(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    created = client.post(f"{CATEGORIES}/", headers=auth(jwt), json={"name": "Kiosk"}).json()
    assert client.delete(f"{CATEGORIES}/{created['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "category.delete")
    other = client.post(f"{CATEGORIES}/", headers=auth(jwt), json={"name": "Kiosk"}).json()

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {entry.id} cannot be undone: a category of that name exists.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }

    db.expire_all()
    assert db.get(Category, created["id"]) is None and db.get(Category, other["id"]) is not None


def test_undo_names_the_entry_when_a_unique_key_is_taken_between_its_check_and_its_write(client, make_user, db):
    """A name taken after the precheck and before the write: the INSERT fails inside the database, and the answer is
    the conflict of the entry whose write failed, in the shape of the precheck's — not a fallback without an entry."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    created = client.post(f"{CATEGORIES}/", headers=auth(jwt), json={"name": "Kiosk"}).json()
    assert client.delete(f"{CATEGORIES}/{created['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "category.delete")

    def name_precheck(statement: str) -> bool:
        # The precheck of the restore's unique key: a category of that name, for this user.
        return "FROM categories" in statement and "categories.name = " in statement

    with held_after(name_precheck, lambda: undo(client, jwt, entry.id)) as (u, _):
        taken = client.post(f"{CATEGORIES}/", headers=auth(jwt), json={"name": "Kiosk"})  # nothing is locked on the categories
        assert taken.status_code == 201, taken.text

    assert u["response"].status_code == 409, u["response"].text
    assert u["response"].json() == {
        "detail": f"Entry {entry.id} cannot be undone: the row changed since.",
        "code": "undo_conflict",
        "request_id": u["response"].headers["X-Request-ID"],
    }
    db.expire_all()
    assert db.get(Category, created["id"]) is None and db.get(Category, taken.json()["id"]) is not None
    assert undo_rows(db, writer.user.id) == [] and agent_rows(db, writer.token.id)[0].undone_at is None


def test_undo_of_a_category_delete_restores_category_rules_budget_and_links(client, make_user, db):
    """The unit of a category delete: the category, its rules, its budget and the links of a categorized and an
    ignored transaction all come back; the ignored one keeps its status, the categorized one its old one."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    drinks = create_category(client, jwt, "Drinks")
    categorized = manual(client, jwt, date="2026-01-05", description="beer", category_id=drinks["id"])
    ignored = manual(client, jwt, date="2026-01-06", description="wine", category_id=drinks["id"])
    assert client.patch(f"{TXNS}/{ignored['id']}", headers=auth(jwt), json={"status": "ignored"}).status_code == 200
    rule = client.post(f"{RULES}/", headers=auth(jwt), json={"name": "beer", "pattern": "bee", "category_id": drinks["id"], "priority": 3}).json()
    budget = client.post(f"{BUDGETS}/", headers=auth(jwt), json={"category_id": drinks["id"], "amount": "100.00"}).json()
    before = {t["id"]: agent_writes.capture_transaction(txn_row(db, t["id"])) for t in (categorized, ignored)}

    assert client.delete(f"{CATEGORIES}/{drinks['id']}", headers=writer.headers).status_code == 204

    unit = agent_rows(db, writer.token.id)
    assert [r.action for r in unit] == ["category.delete", "transaction.update", "transaction.update", "rule.delete", "budget.delete"]
    assert txn_row(db, ignored["id"]).status.value == "ignored" and txn_row(db, ignored["id"]).category_id is None

    # Undo from the middle of the unit: the unit counts as a whole.
    response = undo(client, jwt, unit[2].id)

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 1, "skipped": 0}
    db.expire_all()
    category = db.get(Category, drinks["id"])
    assert category is not None and category.name == "Drinks"
    restored_rule, restored_budget = db.get(Rule, rule["id"]), db.get(Budget, budget["id"])
    assert restored_rule is not None and agent_writes.capture_rule(restored_rule) == unit[3].before
    assert restored_budget is not None and agent_writes.capture_budget(restored_budget) == unit[4].before
    assert {i: agent_writes.capture_transaction(txn_row(db, i)) for i in before} == before
    assert (txn_row(db, categorized["id"]).category_id, txn_row(db, categorized["id"]).status.value) == (drinks["id"], "categorized")
    assert (txn_row(db, ignored["id"]).category_id, txn_row(db, ignored["id"]).status.value) == (drinks["id"], "ignored")
    marked, = undo_rows(db, writer.user.id)
    assert (marked.resource_id, marked.after) == (str(unit[0].id), {"undone_entry_ids": [r.id for r in unit]})
    markers = {(r.undone_by_entry_id, r.undone_at) for r in agent_rows(db, writer.token.id)}
    assert markers == {(marked.id, unit[0].undone_at)} and unit[0].undone_at is not None
    assert client.get(f"{BUDGETS}/", headers=auth(jwt)).status_code == 200
    assert client.get(f"{CATEGORIES}/{drinks['id']}", headers=auth(jwt)).json()["transaction_count"] == 2


def test_undo_of_a_category_delete_conflicts_when_a_link_changed_since(client, make_user, db):
    """The user re-categorized one of the unlinked transactions: the whole unit conflicts, the category stays gone."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    drinks = create_category(client, jwt, "Drinks")
    other = create_category(client, jwt, "Kiosk")
    txn = manual(client, jwt, date="2026-01-05", description="beer", category_id=drinks["id"])
    assert client.delete(f"{CATEGORIES}/{drinks['id']}", headers=writer.headers).status_code == 204
    unit = agent_rows(db, writer.token.id)
    assert client.patch(f"{TXNS}/{txn['id']}", headers=auth(jwt), json={"category_id": other["id"]}).status_code == 200

    response = undo(client, jwt, unit[0].id)

    assert response.status_code == 409 and response.json()["code"] == "undo_conflict", response.text
    db.expire_all()
    assert db.get(Category, drinks["id"]) is None
    assert txn_row(db, txn["id"]).category_id == other["id"]
    assert undo_rows(db, writer.user.id) == []


def test_undo_of_a_category_create_conflicts_when_something_references_it(client, make_user, db):
    """A transaction, a rule or a budget that points at the created category refuses its deletion; the answer names the
    entry and says what references it. Gone one by one, the conflict goes with the last one."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    created = client.post(f"{CATEGORIES}/", headers=writer.headers, json={"name": "Kiosk"}).json()
    entry = entry_by_action(db, writer.token.id, "category.create")
    txn = manual(client, jwt, category_id=created["id"])
    expected = {"detail": f"Entry {entry.id} cannot be undone: a transaction, rule or budget references it.", "code": "undo_conflict"}

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert {k: v for k, v in response.json().items() if k != "request_id"} == expected
    assert db.get(Category, created["id"]) is not None and txn_row(db, txn["id"]).category_id == created["id"]

    assert client.patch(f"{TXNS}/{txn['id']}", headers=auth(jwt), json={"category_id": None, "status": "uncategorized"}).status_code == 200
    rule = client.post(f"{RULES}/", headers=auth(jwt), json={"name": "x", "pattern": "x", "category_id": created["id"]}).json()
    assert undo(client, jwt, entry.id).json()["detail"] == expected["detail"]
    assert client.delete(f"{RULES}/{rule['id']}", headers=auth(jwt)).status_code == 204
    budget = client.post(f"{BUDGETS}/", headers=auth(jwt), json={"category_id": created["id"], "amount": "1.00"}).json()
    assert undo(client, jwt, entry.id).json()["detail"] == expected["detail"]
    assert client.delete(f"{BUDGETS}/{budget['id']}", headers=auth(jwt)).status_code == 204

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    db.expire_all()
    assert db.get(Category, created["id"]) is None


def test_undo_of_a_rule_delete_conflicts_when_its_category_is_gone(client, make_user, db):
    """The user deleted the rule's category after the agent's delete: the rule would point at nothing, so the restore
    is refused, naming the entry and the missing parent. The unit changes nothing."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    food = create_category(client, jwt, "Kiosk")
    rule = client.post(f"{RULES}/", headers=auth(jwt), json={"name": "coffee", "pattern": "cof", "category_id": food["id"]}).json()
    assert client.delete(f"{RULES}/{rule['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "rule.delete")
    assert client.delete(f"{CATEGORIES}/{food['id']}", headers=auth(jwt)).status_code == 204

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {entry.id} cannot be undone: its category is gone.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }
    db.expire_all()
    assert db.get(Rule, rule["id"]) is None
    assert undo_rows(db, writer.user.id) == [] and agent_rows(db, writer.token.id)[0].undone_at is None


def test_undo_of_a_transaction_delete_conflicts_when_its_import_job_is_gone(client, make_user, db):
    """The user cleared the import history after the agent deleted an imported row: its import job is gone, so the
    restore is refused, naming the entry and the missing parent."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])
    imported = client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"][0]
    assert client.delete(f"{TXNS}/{imported['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "transaction.delete")
    assert client.delete(f"{API}/imports/", headers=auth(jwt)).status_code == 204

    response = undo(client, jwt, entry.id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {entry.id} cannot be undone: its import job is gone.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }
    assert txn_row(db, imported["id"]) is None
    assert undo_rows(db, writer.user.id) == [] and agent_rows(db, writer.token.id)[0].undone_at is None


def test_undo_of_a_category_update_writes_the_name_back(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    kiosk = create_category(client, jwt, "Kiosk")
    assert client.patch(f"{CATEGORIES}/{kiosk['id']}", headers=writer.headers, json={"name": "Späti", "color": "#abcdef", "is_income": True}).status_code == 200
    entry = entry_by_action(db, writer.token.id, "category.update")
    txn = manual(client, jwt, category_id=kiosk["id"])

    assert undo(client, jwt, entry.id).json() == {"undone": 1, "skipped": 0}

    db.expire_all()
    row = db.get(Category, kiosk["id"])
    assert (row.name, row.color, row.icon, row.is_income, row.is_default) == ("Kiosk", "#6b7280", None, False, False)
    assert agent_writes.capture_category(row) == entry.before
    assert txn_row(db, txn["id"]).category_id == kiosk["id"]


# ── Who and what ──────────────────────────────────────────────────────────────


def test_undo_of_an_import_start_is_not_undoable(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]], headers=writer.headers)
    entry = entry_by_action(db, writer.token.id, "import.start")
    assert (entry.resource_type, entry.before, entry.after) == ("import_job", None, {"filename": "export.csv"})

    response = undo(client, jwt, entry.id)

    assert response.status_code == 422, response.text
    assert response.json() == {"detail": "This entry cannot be undone.", "code": "not_undoable", "request_id": response.headers["X-Request-ID"]}
    assert undo_rows(db, writer.user.id) == []
    assert agent_rows(db, writer.token.id)[0].undone_at is None
    assert len(client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"]) == 1


def test_an_audit_undo_entry_is_not_undoable(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)
    assert undo(client, jwt, entry.id).status_code == 200
    marked, = undo_rows(db, writer.user.id)

    response = undo(client, jwt, marked.id)

    assert response.status_code == 422 and response.json()["code"] == "not_undoable", response.text
    assert len(undo_rows(db, writer.user.id)) == 1


def test_an_unknown_id_answers_404(client, make_user, db):
    _, jwt = make_user()

    for target in (1, 999_999):
        response = undo(client, jwt, target)
        assert response.status_code == 404, response.text
        # An ApiError (code and request id next to the detail), like every machine-readable answer of the app.
        assert response.json() == {"detail": "Entry not found.", "code": "not_found", "request_id": response.headers["X-Request-ID"]}


def test_the_id_of_another_user_answers_404(client, make_user, db):
    email, jwt = make_user()
    _, other_jwt = make_user()
    writer = fresh_agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)

    response = undo(client, other_jwt, entry.id)

    assert response.status_code == 404 and response.json()["detail"] == "Entry not found.", response.text
    assert txn_row(db, txn["id"]).category_id == food["id"]
    assert undo_rows(db, writer.user.id) == []


def test_an_agent_token_answers_403_on_both_routes(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)

    one = client.post(f"{API}/audit/{entry.id}/undo", headers=writer.headers)
    many = client.post(f"{API}/audit/undo-since", headers=writer.headers, json={"audit_id": entry.id})

    assert one.status_code == 403 and many.status_code == 403, (one.text, many.text)
    assert one.json()["detail"] == many.json()["detail"] == "Not allowed with an agent token."
    assert txn_row(db, txn["id"]).category_id == food["id"]


def test_an_entry_of_the_user_is_not_undoable(client, make_user, db):
    """The caller's own token.create entry exists and is theirs: not a 404, and not undoable in principle."""
    email, jwt = make_user()
    created = client.post(f"{API}/tokens/", headers=auth(jwt), json={"name": "cli", "scopes": ["read"], "password": PASSWORD})
    assert created.status_code == 201, created.text
    own = [e for e in listing(client, jwt) if e["actor"] == "user"]
    assert len(own) == 1

    response = undo(client, jwt, own[0]["id"])

    assert response.status_code == 422 and response.json()["code"] == "not_undoable", response.text


def test_undo_takes_no_body_and_a_non_numeric_id_is_the_frameworks_422(client, make_user, db):
    _, jwt = make_user()
    response = client.post(f"{API}/audit/not-a-number/undo", headers=auth(jwt))
    assert response.status_code == 422 and response.json()["detail"][0]["loc"] == ["path", "entry_id"], response.text


def test_an_agent_write_that_waited_for_an_undo_reads_the_restored_rows(client, make_user, db):
    """The other direction of the token lock: an undo held right after it took the lock, then a write of the same
    token. The write waits in the database; once the undo committed, it judges and records the RESTORED row
    (its before-state is uncategorized), not the one from before its wait."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    food = create_category(client, jwt, "Kiosk")
    txn = manual(client, jwt)
    assert client.post(f"{TXNS}/{txn['id']}/categorize", headers=writer.headers, json={"category_id": food["id"]}).status_code == 200
    entry = entry_by_action(db, writer.token.id, "transaction.categorize")
    locked = threading.Event()
    release = threading.Event()

    def after_cursor(conn, cursor, statement, parameters, context, executemany) -> None:
        # Right after the undo's lock on the token's row: hold it there, before any data row is touched.
        if locked.is_set() or not is_lock(statement) or "api_tokens" not in statement:
            return
        locked.set()
        if not release.wait(TIMEOUT):
            raise RuntimeError("the undo was never released after its token lock")

    event.listen(engine, "after_cursor_execute", after_cursor)
    try:
        u_thread, u = request_in_thread(lambda: client.post(f"{API}/audit/{entry.id}/undo", headers=auth(jwt)))
        assert locked.wait(TIMEOUT), "the undo never locked the token's row"
        a_thread, a = request_in_thread(lambda: client.patch(f"{TXNS}/{txn['id']}", headers=writer.headers, json={"description": "Tea"}))
        try:
            wait_for_lock_waiters(1)
            assert "response" not in a, "the agent's write did not wait for the undo"
        finally:
            release.set()
        u_thread.join(TIMEOUT)
        a_thread.join(TIMEOUT)
        assert not u_thread.is_alive() and not a_thread.is_alive(), "a request did not finish"
    finally:
        release.set()
        event.remove(engine, "after_cursor_execute", after_cursor)

    assert u["response"].status_code == 200 and u["response"].json() == {"undone": 1, "skipped": 0}, u["response"].text
    assert a["response"].status_code == 200, a["response"].text
    row = txn_row(db, txn["id"])
    assert (row.description, row.category_id, row.status.value) == ("Tea", None, "uncategorized")
    update = entry_by_action(db, writer.token.id, "transaction.update")
    assert (update.before["status"], update.before["category_id"], update.after["status"]) == ("uncategorized", None, "uncategorized")


# ── POST /audit/undo-since ───────────────────────────────────────────────────


def ignored_after_categorize(client, jwt, db, writer):
    """Two agent requests on one transaction: categorize into Kiosk, then ignore. (txn, kiosk, first entry, second entry)."""
    txn, kiosk, first = categorized_pair(client, jwt, db, writer)
    assert client.patch(f"{TXNS}/{txn['id']}", headers=writer.headers, json={"status": "ignored"}).status_code == 200
    second = entry_by_action(db, writer.token.id, "transaction.update")
    assert (second.before["status"], second.after["status"]) == ("categorized", "ignored")
    return txn, kiosk, first, second


def test_undo_since_reverts_in_reverse_order(client, make_user, db):
    """Categorize, then ignore, undone from the categorize on: the newest unit first (the ignore), then the older
    one, so each is judged against the state its action left. The transaction is exactly as before the first request."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, kiosk, first, second = ignored_after_categorize(client, jwt, db, writer)
    before = {**agent_writes.capture_transaction(txn_row(db, txn["id"])), "category_id": None, "status": "uncategorized"}
    units = {first.id, second.id}

    response = undo_since(client, jwt, first.id)

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 2, "skipped": 0}
    assert agent_writes.capture_transaction(txn_row(db, txn["id"])) == before
    marked = undo_rows(db, writer.user.id)
    assert [m.resource_id for m in marked] == [str(second.id), str(first.id)]  # newest unit first
    assert [m.after for m in marked] == [{"undone_entry_ids": [second.id]}, {"undone_entry_ids": [first.id]}]
    assert {m.request_id for m in marked} == {response.headers["X-Request-ID"]}
    assert [(m.actor, m.api_token_id) for m in marked] == [("user", None)] * 2
    by_id = {r.id: r for r in agent_rows(db, writer.token.id)}
    assert {by_id[i].undone_by_entry_id for i in units} == {m.id for m in marked}
    assert all(by_id[i].undone_at is not None for i in units)
    # The same range again: both units are already undone.
    assert undo_since(client, jwt, first.id).json() == {"undone": 0, "skipped": 2}
    assert len(undo_rows(db, writer.user.id)) == 2


def test_undo_since_reports_skipped(client, make_user, db):
    """An import.start unit inside the range is skipped (no inverse) and an already undone unit is skipped; the
    rest is undone. Counted in units."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, kiosk, first, second = ignored_after_categorize(client, jwt, db, writer)
    assert undo(client, jwt, second.id).json() == {"undone": 1, "skipped": 0}  # the newest unit, undone before
    upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]], headers=writer.headers)
    start = entry_by_action(db, writer.token.id, "import.start")
    third = client.post(f"{TXNS}/", headers=writer.headers, json=_payload(date="2026-03-01", description="created after"))
    assert third.status_code == 201, third.text
    created = entry_by_action(db, writer.token.id, "transaction.create")
    assert first.id < second.id < start.id < created.id
    assert len(client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"]) == 3

    response = undo_since(client, jwt, first.id)

    assert response.status_code == 200, response.text
    # undone: first (categorize) and the created transaction; skipped: second (already undone) and import.start.
    assert response.json() == {"undone": 2, "skipped": 2}
    row = txn_row(db, txn["id"])
    assert (row.category_id, row.status.value) == (None, "uncategorized")  # first undone; second was already
    assert txn_row(db, third.json()["id"]) is None
    marked = undo_rows(db, writer.user.id)
    assert [m.resource_id for m in marked] == [str(second.id), str(created.id), str(first.id)]
    assert agent_rows(db, writer.token.id)[[r.id for r in agent_rows(db, writer.token.id)].index(start.id)].undone_at is None
    assert len(client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"]) == 2  # the imported row stays
    # A range of nothing but skipped units.
    assert undo_since(client, jwt, start.id).json() == {"undone": 0, "skipped": 2}


def test_undo_since_with_one_conflicting_unit_changes_nothing_at_all(client, make_user, db):
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, kiosk, first, second = ignored_after_categorize(client, jwt, db, writer)
    other = client.post(f"{TXNS}/", headers=writer.headers, json=_payload(date="2026-03-01", description="another"))
    assert other.status_code == 201, other.text
    # The user edits the row of the newest unit: its undo conflicts, and the older unit must not be undone either.
    assert client.patch(f"{TXNS}/{txn['id']}", headers=auth(jwt), json={"description": "Edited"}).status_code == 200
    rows_before = [(r.id, r.action, r.undone_at) for r in all_rows(db, writer.user.id)]

    response = undo_since(client, jwt, first.id)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": f"Entry {second.id} cannot be undone: the row changed since.",
        "code": "undo_conflict",
        "request_id": response.headers["X-Request-ID"],
    }
    assert txn_row(db, other.json()["id"]) is not None  # the newest unit (a create) would have been deleted
    row = txn_row(db, txn["id"])
    assert (row.category_id, row.status.value, row.description) == (kiosk["id"], "ignored", "Edited")
    assert undo_rows(db, writer.user.id) == []
    assert [(r.id, r.action, r.undone_at) for r in all_rows(db, writer.user.id)] == rows_before


def test_undo_since_counts_a_unit_as_a_whole_from_its_middle(client, make_user, db):
    """audit_id pointing into the middle of a unit still undoes the whole unit, and the older ones before it."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    food = create_category(client, jwt, "Kiosk")
    ids = [manual(client, jwt, date=f"2026-01-0{i}", description=f"coffee {i}")["id"] for i in (5, 6, 7)]
    assert client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": ids, "category_id": food["id"]}).status_code == 200
    unit = agent_rows(db, writer.token.id)
    assert len(unit) == 3

    response = undo_since(client, jwt, unit[1].id)

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 1, "skipped": 0}
    assert all(txn_row(db, i).category_id is None for i in ids)
    marked, = undo_rows(db, writer.user.id)
    assert marked.after == {"undone_entry_ids": [r.id for r in unit]} and marked.resource_id == str(unit[0].id)
    # From the newest row of the unit on: the unit still counts as a whole, so it counts (already undone).
    assert undo_since(client, jwt, unit[2].id).json() == {"undone": 0, "skipped": 1}


def test_undo_since_answers_404_for_an_unknown_or_foreign_audit_id(client, make_user, db):
    email, jwt = make_user()
    _, other_jwt = make_user()
    writer = fresh_agent(db, email)
    txn, kiosk, first, second = ignored_after_categorize(client, jwt, db, writer)

    for caller, target in ((jwt, 999_999), (other_jwt, first.id), (other_jwt, 999_999)):
        response = undo_since(client, caller, target)
        assert response.status_code == 404, response.text
        assert response.json() == {"detail": "Entry not found.", "code": "not_found", "request_id": response.headers["X-Request-ID"]}
    assert txn_row(db, txn["id"]).status.value == "ignored"
    assert undo_rows(db, writer.user.id) == []


def test_undo_since_from_a_user_entry_still_reaches_the_agent_rows_above_it(client, make_user, db):
    """The anchor only has to belong to the caller: one of the user's own entries below agent units is a valid
    starting point, and the user's rows in the range are not units (they are never counted)."""
    email, jwt = make_user()
    created = client.post(f"{API}/tokens/", headers=auth(jwt), json={"name": "cli", "scopes": ["read"], "password": PASSWORD})
    assert created.status_code == 201, created.text
    writer = fresh_agent(db, email)
    txn, kiosk, first, second = ignored_after_categorize(client, jwt, db, writer)
    own = next(e for e in all_rows(db, writer.user.id) if e.action == "token.create")
    assert own.actor == "user" and own.id < first.id

    response = undo_since(client, jwt, own.id)

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 2, "skipped": 0}
    assert txn_row(db, txn["id"]).status.value == "uncategorized"


@pytest.mark.parametrize("body", [{}, {"audit_id": 0}, {"audit_id": -1}, {"audit_id": "3"}, {"audit_id": 1.5}, {"audit_id": None}, {"audit_id": True}])
def test_undo_since_refuses_an_audit_id_that_is_not_a_whole_number_from_one(client, make_user, body):
    _, jwt = make_user()

    response = client.post(f"{API}/audit/undo-since", headers=auth(jwt), json=body)

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "audit_id"]


def test_undo_since_ignores_an_extra_key_beside_the_audit_id(client, make_user, db):
    """The body names one key; a client that sends more gets the route's answer, not a refusal of the extra."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, kiosk, first, second = ignored_after_categorize(client, jwt, db, writer)

    response = client.post(f"{API}/audit/undo-since", headers=auth(jwt), json={"audit_id": first.id, "extra": "x"})

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 2, "skipped": 0}


def test_undo_since_locks_the_token_rows_in_ascending_order(client, make_user, db):
    """Two tokens' units in one range: both token rows are locked first, ascending id, before any data row."""
    from sqlalchemy import event

    email, jwt = make_user()
    first_agent = fresh_agent(db, email)
    second_agent = fresh_agent(db, email)
    t_one = manual(client, jwt, date="2026-01-05", description="one")
    t_two = manual(client, jwt, date="2026-01-06", description="two")
    assert client.post(f"{TXNS}/{t_one['id']}/categorize", headers=first_agent.headers, json={"category_id": create_category(client, jwt, "Kiosk")["id"]}).status_code == 200
    assert client.post(f"{TXNS}/{t_two['id']}/categorize", headers=second_agent.headers, json={"category_id": create_category(client, jwt, "Food")["id"]}).status_code == 200
    statements: list[str] = []
    recorded: list[tuple] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))
        recorded.append((statement, parameters))

    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        start = entry_by_action(db, first_agent.token.id, "transaction.categorize").id
        response = undo_since(client, jwt, start)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 2, "skipped": 0}
    token_locks = [s for s in statements if "FROM api_tokens" in s and "FOR UPDATE" in s]
    # One statement for both tokens, ascending id, before the first data row is locked.
    assert len(token_locks) == 1, token_locks
    assert " api_tokens.id IN (" in token_locks[0] and token_locks[0].endswith("ORDER BY api_tokens.id FOR UPDATE")
    first_data = next(i for i, s in enumerate(statements) if "FROM transactions" in s and "FOR UPDATE" in s)
    assert statements.index(token_locks[0]) < first_data
    # The two tokens, in ascending order, in the parameters of that statement.
    lock_call = next(c for c in recorded if "FROM api_tokens" in c[0] and "FOR UPDATE" in c[0])
    assert list(lock_call[1].values()) == sorted([first_agent.token.id, second_agent.token.id])


def test_undo_since_locks_the_data_rows_per_table_in_ascending_id_order_before_the_first_write(client, make_user, db):
    """Two units whose rows, in the units' order, would be locked newest first and table by table (a rule before the
    transactions): every table's rows are locked in ONE statement, ascending by id, before the first write, whatever
    the order of the units. A bulk write of another token updates ascending ids, so the two never take the same rows
    in opposite orders. The tables go in the order of an account deletion: transactions before rules."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    food = create_category(client, jwt, "Kiosk")
    first = manual(client, jwt, date="2026-01-05", description="five")
    second = manual(client, jwt, date="2026-01-06", description="six")
    third = manual(client, jwt, date="2026-01-07", description="seven")
    assert first["id"] < second["id"] < third["id"]
    # The older unit: a bulk over the two newest rows. The newer unit: the oldest row, categorized with a new rule.
    assert client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": [third["id"], second["id"]], "category_id": food["id"]}).status_code == 200
    assert client.post(f"{TXNS}/{first['id']}/categorize", headers=writer.headers, json={"category_id": food["id"], "create_rule": True, "rule_pattern": "five"}).status_code == 200
    unit_rows = agent_rows(db, writer.token.id)
    assert [r.action for r in unit_rows] == ["transaction.categorize", "transaction.categorize", "transaction.categorize", "rule.create"]
    rule_id = int(unit_rows[-1].resource_id)
    recorded: list[tuple[str, dict]] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        recorded.append((" ".join(statement.split()), parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        response = undo_since(client, jwt, unit_rows[0].id)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 2, "skipped": 0}
    locks = [(i, s, p) for i, (s, p) in enumerate(recorded) if "FOR UPDATE" in s]
    token_locks = [(i, s, p) for i, s, p in locks if "api_tokens" in s]
    data_locks = [(i, s, p) for i, s, p in locks if "api_tokens" not in s]
    by_table: dict[str, list] = {}
    for i, s, p in data_locks:
        by_table.setdefault(s.split(" FROM ")[1].split(" ")[0], []).append((i, s, p))
    # One statement per table, each id of the range in it, ascending, and the ids in the parameters in that order.
    assert list(by_table) == ["transactions", "rules"], by_table
    expected = {"transactions": [first["id"], second["id"], third["id"]], "rules": [rule_id]}
    for table, found in by_table.items():
        (i, statement, parameters), = found
        assert f" {table}.id IN (" in statement and statement.endswith(f"ORDER BY {table}.id FOR UPDATE"), statement
        assert [value for key, value in parameters.items() if key.startswith("id_")] == expected[table]
    # After the token's row, before the first write: no row is judged, written or deleted ahead of its table's lock.
    first_write = next(i for i, (s, _) in enumerate(recorded) if s.startswith(("INSERT", "UPDATE", "DELETE")))
    assert token_locks and max(i for i, _, _ in token_locks) < min(i for i, _, _ in data_locks) < max(i for i, _, _ in data_locks) < first_write
    assert [txn_row(db, t["id"]).category_id for t in (first, second, third)] == [None, None, None]
    assert db.get(Rule, rule_id) is None


# ── The listing ──────────────────────────────────────────────────────────────


def test_the_listing_names_undone_and_undoable(client, make_user, db):
    """Every entry carries the two booleans. undoable: an agent row of an action that has an inverse, also after
    the unit was undone; undone: the unit was undone. A user's rows, import.start and audit.undo never are."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    assert client.post(f"{API}/tokens/", headers=auth(jwt), json={"name": "cli", "scopes": ["read"], "password": PASSWORD}).status_code == 201
    txn, kiosk, entry = categorized_pair(client, jwt, db, writer)
    upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]], headers=writer.headers)
    start = entry_by_action(db, writer.token.id, "import.start")

    entries = {e["id"]: e for e in listing(client, jwt)}

    assert entries[entry.id]["undone"] is False and entries[entry.id]["undoable"] is True
    assert entries[start.id]["undoable"] is False and entries[start.id]["undone"] is False
    own = next(e for e in entries.values() if e["action"] == "token.create")
    assert own["undoable"] is False and own["undone"] is False
    assert all(isinstance(e["undone"], bool) and isinstance(e["undoable"], bool) for e in entries.values())

    assert undo(client, jwt, entry.id).status_code == 200

    entries = {e["id"]: e for e in listing(client, jwt)}
    assert entries[entry.id]["undone"] is True and entries[entry.id]["undoable"] is True
    marked = next(e for e in entries.values() if e["action"] == "audit.undo")
    assert marked["undoable"] is False and marked["undone"] is False


def test_the_services_undoable_actions_are_the_contracts_list():
    """The listing's undoable is judged per action; the service's set is exactly the contract's: every agent action
    but import.start, and never audit.undo (a drift between the two lists fails here)."""
    from app.services.undo_service import UNDOABLE_ACTIONS as service

    assert service == UNDOABLE_ACTIONS
    assert "import.start" not in service and "audit.undo" not in service
    assert len(service) == 16


def test_the_listing_runs_no_query_per_row(client, make_user, db):
    """undone and undoable come from the loaded columns: a page of many entries is one query, not one per row."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    for day in ("2026-01-05", "2026-01-06", "2026-01-07"):
        manual(client, jwt, date=day, description=f"coffee {day}")
    food = create_category(client, jwt, "Kiosk")
    assert client.post(f"{TXNS}/bulk-categorize", headers=writer.headers, json={"transaction_ids": [t["id"] for t in client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"]], "category_id": food["id"]}).status_code == 200
    assert undo(client, jwt, agent_rows(db, writer.token.id)[0].id).status_code == 200
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", record)
    try:
        entries = listing(client, jwt)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert len(entries) == 4 and sum(e["undoable"] for e in entries) == 3 and sum(e["undone"] for e in entries) == 3
    on_audit = [s for s in statements if "FROM audit_log" in s]
    assert len(on_audit) == 1, on_audit


# ── The OpenAPI document ─────────────────────────────────────────────────────


def _operations() -> dict[tuple[str, str], dict]:
    from app.main import app

    return {
        (method.upper(), path): operation
        for path, item in app.openapi()["paths"].items()
        for method, operation in item.items()
        if method in {"get", "post", "put", "patch", "delete"}
    }


def test_the_document_names_both_undo_operations():
    operations = _operations()
    one = operations[("POST", "/api/v1/audit/{entry_id}/undo")]
    many = operations[("POST", "/api/v1/audit/undo-since")]

    assert one["operationId"] == "audit_undo" and one["summary"] == "Undo what one agent request did, as a whole"
    assert many["operationId"] == "audit_undo_since"
    assert many["summary"] == "Undo every agent request from one audit entry on, newest first"
    assert [p["name"] for p in one["parameters"]] == ["entry_id"]
    assert one["parameters"][0]["in"] == "path" and one["parameters"][0]["required"] is True
    assert one["parameters"][0]["schema"]["type"] == "integer"
    assert "requestBody" not in one  # no body


def test_the_document_declares_what_the_undo_routes_answer_and_take():
    operations = _operations()
    for key in (("POST", "/api/v1/audit/{entry_id}/undo"), ("POST", "/api/v1/audit/undo-since")):
        schema = operations[key]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema == {"$ref": "#/components/schemas/UndoResult"}, schema
    body = operations[("POST", "/api/v1/audit/undo-since")]["requestBody"]
    assert body["required"] is True
    schema = body["content"]["application/json"]["schema"]
    assert schema["$ref"].endswith("/UndoSinceRequest")
    assert list(app_components()["UndoResult"]["properties"]) == ["undone", "skipped"]
    assert all(app_components()["UndoResult"]["properties"][k]["type"] == "integer" for k in ("undone", "skipped"))
    assert list(app_components()["UndoSinceRequest"]["properties"]) == ["audit_id"]
    assert app_components()["UndoSinceRequest"]["required"] == ["audit_id"]
    audit_id = app_components()["UndoSinceRequest"]["properties"]["audit_id"]
    integer_branches = [branch for branch in audit_id.get("anyOf", [audit_id]) if branch.get("type") == "integer"]
    assert len(integer_branches) == 1 and integer_branches[0]["minimum"] == 1  # 1.0 in the document: a number


def app_components() -> dict:
    from app.main import app

    return app.openapi()["components"]["schemas"]


def test_the_document_declares_the_two_listing_booleans():
    properties = app_components()["AuditEntryResponse"]["properties"]
    assert properties["undone"] == {"type": "boolean", "title": "Undone"}
    assert properties["undoable"] == {"type": "boolean", "title": "Undoable"}
    assert {"undone", "undoable"} <= set(app_components()["AuditEntryResponse"]["required"])


# ── Concurrency ───────────────────────────────────────────────────────────────


def test_undo_waits_for_a_write_of_the_same_token(client, make_user, db):
    """A write of the token is held between its count and its write on the very row the undo compares; the undo
    arrives behind it and must wait for the token's row lock, then judge the committed row (edited: a conflict).
    Without the lock it read the stale row, restored it and let the agent's write land on top: 200 and a mess."""
    email, jwt = make_user()
    writer = agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)

    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: client.patch(f"{TXNS}/{txn['id']}", headers=writer.headers, json={"description": "Tea"}))
        assert rendezvous.a_counted.wait(TIMEOUT), "the agent's write never reached its count"
        u_thread, u = request_in_thread(lambda: client.post(f"{API}/audit/{entry.id}/undo", headers=auth(jwt)))
        try:
            wait_for_lock_waiters(1)
            assert "response" not in u, "the undo answered while the agent's write was still uncommitted"
        finally:
            rendezvous.release_a.set()
        a_thread.join(TIMEOUT)
        u_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not u_thread.is_alive(), "a request did not finish"

    assert a["response"].status_code == 200, a["response"].text
    assert u["response"].status_code == 409, u["response"].text
    assert u["response"].json() == {
        "detail": f"Entry {entry.id} cannot be undone: the row changed since.",
        "code": "undo_conflict",
        "request_id": u["response"].headers["X-Request-ID"],
    }
    row = txn_row(db, txn["id"])
    assert (row.description, row.category_id, row.status.value) == ("Tea", food["id"], "categorized")
    assert [r.action for r in agent_rows(db, writer.token.id)] == ["transaction.categorize", "transaction.update"]
    assert undo_rows(db, writer.user.id) == []


def test_a_second_undo_that_waited_for_the_token_lock_answers_already_undone(client, make_user, db):
    """Two undos of one single-row unit: the first holds the token's row lock, the second waits there, its anchor read
    already done. Under the lock the unit is read afresh (populate_existing), so the second sees the markers the first
    committed: 409 already_undone and one audit.undo row. On the anchor it read before the wait it would judge the
    restored row a conflict."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)
    assert [r.id for r in agent_rows(db, writer.token.id)] == [entry.id]  # the anchor is the whole unit

    with held_after(is_lock, lambda: undo(client, jwt, entry.id)) as (first, join):
        second_thread, second = request_in_thread(lambda: undo(client, jwt, entry.id))
        join(second_thread)
        wait_for_lock_waiters(1)
        assert "response" not in second, "the second undo did not wait for the first"

    assert first["response"].status_code == 200, first["response"].text
    assert second["response"].status_code == 409, second["response"].text
    assert second["response"].json() == {
        "detail": "This entry was already undone.",
        "code": "already_undone",
        "request_id": second["response"].headers["X-Request-ID"],
    }
    row = txn_row(db, txn["id"])
    assert (row.category_id, row.status.value) == (None, "uncategorized")
    marked, = undo_rows(db, writer.user.id)
    assert [r.undone_by_entry_id for r in agent_rows(db, writer.token.id)] == [marked.id]


def test_undo_since_skips_a_unit_undone_while_it_waited_for_the_token_lock(client, make_user, db):
    """A single undo of the newest unit holds the token's row while an undo-since of the whole range arrives, reads its
    units and waits for the lock. Read again under it, the unit undone meanwhile counts as skipped; on the units read
    before the wait it would apply that unit again and conflict on the restored row."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    txn, kiosk, first, second = ignored_after_categorize(client, jwt, db, writer)

    with held_after(is_lock, lambda: undo(client, jwt, second.id)) as (one, join):
        since_thread, since = request_in_thread(lambda: undo_since(client, jwt, first.id))
        join(since_thread)
        wait_for_lock_waiters(1)
        assert "response" not in since, "the undo-since did not wait for the single undo"

    assert one["response"].json() == {"undone": 1, "skipped": 0}, one["response"].text
    assert since["response"].status_code == 200, since["response"].text
    assert since["response"].json() == {"undone": 1, "skipped": 1}
    row = txn_row(db, txn["id"])
    assert (row.category_id, row.status.value) == (None, "uncategorized")
    marked = undo_rows(db, writer.user.id)
    assert [m.resource_id for m in marked] == [str(second.id), str(first.id)]  # the single undo's, then the undo-since's
    assert [m.after for m in marked] == [{"undone_entry_ids": [second.id]}, {"undone_entry_ids": [first.id]}]


def data_lock(table: str):
    """The undo's lock on a table's rows (undo_service.lock_rows): the statement it is held after."""
    return lambda statement: f"FROM {table}" in statement and "FOR UPDATE" in statement


def user_update(statement: str) -> bool:
    return "UPDATE transactions SET" in statement


def test_an_undo_and_a_rule_update_with_its_apply_never_deadlock(client, make_user, db):
    """The residual deadlock of the undo review: the undo locks its rows transactions first and rules after; a rule
    update of another token with its apply (mode all) locked the rule first (its UPDATE) and the transaction then.
    Held between the two, the cycle closed and PostgreSQL aborted one side with a 500.

    One lock order now (services/lock_order.py): the rule update locks the transactions its apply may change
    before it touches the rule, so it waits for the undo's lock on the transaction. The undo, held right after
    that lock, is let go and finishes; the rule update then runs on the restored rule and transaction: both
    answer, neither with a 500, and the committed state is the rule update's."""
    email, jwt = make_user()
    a, b = fresh_agent(db, email), fresh_agent(db, email)
    kiosk, a_cat, other = (create_category(client, jwt, name) for name in ("Kiosk", "ZZ A", "ZZ Other"))
    txn = manual(client, jwt, description="Coffee")
    rule = client.post(f"{RULES}/", headers=auth(jwt), json={"name": "coffee", "pattern": "Cof", "category_id": kiosk["id"]}).json()
    assert txn_row(db, txn["id"]).category_id == kiosk["id"]
    # The unit: the rule's category changed to A's; its apply (mode all) moved the transaction with it.
    assert client.patch(f"{RULES}/{rule['id']}", headers=a.headers, json={"category_id": a_cat["id"]}, params={"apply_mode": "all"}).status_code == 200
    rows = agent_rows(db, a.token.id)
    assert [r.action for r in rows] == ["rule.update", "transaction.categorize"]
    assert txn_row(db, txn["id"]).category_id == a_cat["id"]

    with held_after(data_lock("transactions"), lambda: undo(client, jwt, rows[0].id)) as (u, join):
        # The undo holds the transaction's row; the other token's rule update (category ZZ Other, apply all) arrives.
        b_thread, w = request_in_thread(
            lambda: client.patch(f"{RULES}/{rule['id']}", headers=b.headers, json={"category_id": other["id"]}, params={"apply_mode": "all"})
        )
        join(b_thread)
        wait_for_lock_waiters(1)  # it waits for the undo's lock on the transaction: transactions before rules
        assert "response" not in w, "the rule update did not wait for the undo"

    assert u["response"].status_code == 200, u["response"].text
    assert u["response"].json() == {"undone": 1, "skipped": 0}
    assert w["response"].status_code == 200, w["response"].text
    db.expire_all()
    assert (txn_row(db, txn["id"]).category_id, txn_row(db, txn["id"]).status.value) == (other["id"], "categorized")
    assert db.get(Rule, rule["id"]).category_id == other["id"]
    assert [m.resource_id for m in undo_rows(db, a.user.id)] == [str(rows[0].id)]
    assert [r.action for r in agent_rows(db, b.token.id)] == ["rule.update", "transaction.categorize"]


def test_an_undo_and_the_cleared_import_history_never_deadlock(client, make_user, db):
    """The opposite-order pair the review found outside the order: the clear-history (DELETE /api/v1/imports/) ran its
    bulk DELETE on import_jobs and let the database's SET NULL on transactions.import_job_id touch the job's
    transactions after — import_jobs, then transactions, while it held the job's row. An undo holding FOR UPDATE on
    an imported transaction of that job and restoring a deleted imported row (its INSERT takes the key-share lock on
    the job) takes transactions, then import_jobs. Held right after its lock on the transaction, with the clear-history
    waiting on that transaction, the undo's restore waited on the job: PostgreSQL aborted the clear-history with a 500
    (DeadlockDetected) and the undo answered 200.

    The clear-history locks the user's transactions of those jobs first now (transactions, then import_jobs, as the
    undo and the account deletion do): it waits for the undo's lock, the undo finishes, and it clears the history on
    the restored rows. Both answer, neither with a 500."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    job = upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"], ["2026-01-08", "-2.00", "Metzger"]])
    t1, t2 = sorted(client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"], key=lambda t: t["id"])
    assert {txn_row(db, t["id"]).import_job_id for t in (t1, t2)} == {job["id"]}
    # The older unit: T1 categorised — a row the undo locks FOR UPDATE. The newer one: T2 deleted — restored by an
    # INSERT under the job, which the undo-since applies first.
    assert client.post(f"{TXNS}/{t1['id']}/categorize", headers=writer.headers, json={"category_id": create_category(client, jwt, "Kiosk")["id"]}).status_code == 200
    assert client.delete(f"{TXNS}/{t2['id']}", headers=writer.headers).status_code == 204
    categorize_entry = entry_by_action(db, writer.token.id, "transaction.categorize")
    delete_entry = entry_by_action(db, writer.token.id, "transaction.delete")

    with held_after(data_lock("transactions"), lambda: undo_since(client, jwt, categorize_entry.id)) as (u, join):
        clear_thread, cleared = request_in_thread(lambda: client.delete(f"{API}/imports/", headers=auth(jwt)))
        join(clear_thread)
        wait_for_lock_waiters(1)  # the clear-history waits for the undo's lock on T1
        assert "response" not in cleared, "the clear-history answered while the undo held the transaction"

    assert u["response"].status_code == 200, u["response"].text
    assert u["response"].json() == {"undone": 2, "skipped": 0}
    assert cleared["response"].status_code == 204, cleared["response"].text
    assert db.query(ImportJob).filter(ImportJob.user_id == writer.user.id).count() == 0
    restored, uncategorized = txn_row(db, t2["id"]), txn_row(db, t1["id"])
    assert (restored.description, restored.import_job_id) == ("Metzger", None)  # back under the job, then unlinked by the clear
    assert (uncategorized.category_id, uncategorized.status.value, uncategorized.import_job_id) == (None, "uncategorized", None)
    assert [m.resource_id for m in undo_rows(db, writer.user.id)] == [str(delete_entry.id), str(categorize_entry.id)]
    assert client.get(f"{API}/imports/", headers=auth(jwt)).json() == []


class HeldEdit(threading.Thread):
    """A session of the user's with an uncommitted edit of one transaction: it holds the row's lock from `locked` on
    until `release()` — or until TIMEOUT — then commits. The user's write in flight while an agent's request arrives."""

    def __init__(self, txn_id: int, **values) -> None:
        super().__init__(daemon=True)
        self.txn_id, self.values = txn_id, values
        self.locked = threading.Event()
        self._release = threading.Event()

    def run(self) -> None:
        with SessionLocal() as session:
            session.execute(update(Transaction).where(Transaction.id == self.txn_id).values(**self.values))
            self.locked.set()
            self._release.wait(TIMEOUT)
            session.commit()

    def release(self) -> None:
        self._release.set()


def test_a_category_delete_captures_its_before_states_under_the_lock(client, make_user, db):
    """The window the review found: the agent's delete captured the category, its transactions, its rules and its
    budget before category_service.lock_tree took the data locks — only the token's row was held. A user's write in
    flight on a linked transaction (its UPDATE holds the row, not yet committed) was invisible to those captures; the
    locks waited for it, it committed, and the delete went on with the stale before-state in its audit rows, which
    the undo wrote back over the user's change.

    The locks come first now (lock_tree through _deletable_category, lock_order.py) and the captures read the rows as
    they were locked: the user's edit has landed by then, the audit before-state is the state at delete time, and the
    undo restores exactly that."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    kiosk = create_category(client, jwt, "Kiosk")
    txn = manual(client, jwt, description="Coffee", category_id=kiosk["id"])
    edit = HeldEdit(txn["id"], description="Tea")
    edit.start()
    assert edit.locked.wait(TIMEOUT), "the user's edit never took the row"

    delete_thread, deleted = request_in_thread(lambda: client.delete(f"{CATEGORIES}/{kiosk['id']}", headers=writer.headers))
    try:
        wait_for_lock_waiters(1)  # the delete waits for the user's edit: the locks come before the captures now
        assert "response" not in deleted, "the delete answered while the user's edit held the row"
    finally:
        edit.release()
        edit.join(TIMEOUT)
    delete_thread.join(TIMEOUT)
    assert not delete_thread.is_alive(), "the delete did not finish"

    assert deleted["response"].status_code == 204, deleted["response"].text
    unit = agent_rows(db, writer.token.id)
    assert [r.action for r in unit] == ["category.delete", "transaction.update"]
    link = unit[1]
    assert (link.before["description"], link.after["description"]) == ("Tea", "Tea")  # the state at delete time
    assert (link.before["category_id"], link.after["category_id"]) == (kiosk["id"], None)
    assert txn_row(db, txn["id"]).category_id is None

    response = undo(client, jwt, link.id)

    assert response.status_code == 200, response.text
    assert response.json() == {"undone": 1, "skipped": 0}
    row = txn_row(db, txn["id"])
    assert (row.description, row.category_id) == ("Tea", kiosk["id"])  # the user's edit stands, the link is back
    assert agent_writes.capture_transaction(row) == link.before
    marked, = undo_rows(db, writer.user.id)
    assert marked.after == {"undone_entry_ids": [r.id for r in unit]}


# ── The gaps the undo review named ───────────────────────────────────────────


@pytest.mark.parametrize("how_it_ends", ["committed", "rolled back"])
def test_an_undo_waits_for_another_token_s_patch_that_holds_the_transaction_s_row_lock(client, make_user, db, monkeypatch, how_it_ends):
    """A PATCH of another token holds the row lock of a transaction — its UPDATE ran, its transaction is open — while
    the undo of a unit on that transaction runs. The undo does not wait for that token's row (it is another token):
    it waits for the transaction's row at its lock_rows, then judges the row as it was committed after the wait.
    The PATCH committed and changed the row: 409 naming the entry, the PATCH's state stands. The PATCH rolled back
    (its audit write failed after the UPDATE): 200, the row is restored. Neither way a 500, and the undo never
    answers while the PATCH holds the row."""
    email, jwt = make_user()
    writer = fresh_agent(db, email)
    other = fresh_agent(db, email)
    txn, food, entry = categorized_pair(client, jwt, db, writer)
    if how_it_ends == "rolled back":

        def failing_audit_rows(*args, **kwargs):
            raise RuntimeError("injected: the audit write fails after the UPDATE")

        monkeypatch.setattr("app.api.v1.transactions.audit_rows", failing_audit_rows)

    with held_after(user_update, lambda: client.patch(f"{TXNS}/{txn['id']}", headers=other.headers, json={"description": "Tea"})) as (w, join):
        u_thread, u = request_in_thread(lambda: undo(client, jwt, entry.id))
        join(u_thread)
        wait_for_lock_waiters(1)
        assert "response" not in u, "the undo answered while the PATCH held the transaction's row"

    assert u["response"].status_code in (200, 409), u["response"].text
    row = txn_row(db, txn["id"])
    if how_it_ends == "committed":
        assert w["response"].status_code == 200, w["response"].text
        assert u["response"].status_code == 409, u["response"].text
        assert u["response"].json() == {
            "detail": f"Entry {entry.id} cannot be undone: the row changed since.",
            "code": "undo_conflict",
            "request_id": u["response"].headers["X-Request-ID"],
        }
        assert (row.description, row.category_id, row.status.value) == ("Tea", food["id"], "categorized")
        assert undo_rows(db, writer.user.id) == [] and agent_rows(db, writer.token.id)[0].undone_at is None
    else:
        assert w["response"].status_code == 500, w["response"].text  # the injected failure, after the row was written
        assert u["response"].json() == {"undone": 1, "skipped": 0}, u["response"].text
        assert (row.description, row.category_id, row.status.value) == ("Coffee", None, "uncategorized")
        assert agent_rows(db, other.token.id) == []  # the PATCH's audit row went back with its rollback
        marked, = undo_rows(db, writer.user.id)
        assert agent_rows(db, writer.token.id)[0].undone_by_entry_id == marked.id


def test_an_integrity_error_inside_a_multi_row_unit_names_the_entry_and_restores_nothing(client, make_user, db):
    """A unit of several rows — a category delete with the link of a transaction, its rule and its budget — passes
    every check, and a write fails inside the database: the old id of the rule was reused between the checks and the
    writes (a rule with that id exists now, pointing at another category). The category was inserted again already
    (the parents come first); the rule's INSERT breaks on the primary key. The answer is the conflict of the entry
    whose write failed — the rule's, not the unit's oldest — and the rollback takes the category with it: nothing of
    the unit is restored, no audit.undo row, no marker, and the reused row stays as it is."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    kiosk, drinks = create_category(client, jwt, "Kiosk"), create_category(client, jwt, "Drinks")
    beer = manual(client, jwt, description="beer", category_id=drinks["id"])
    rule = client.post(f"{RULES}/", headers=auth(jwt), json={"name": "beer", "pattern": "bee", "category_id": drinks["id"]}).json()
    budget = client.post(f"{BUDGETS}/", headers=auth(jwt), json={"category_id": drinks["id"], "amount": "100.00"}).json()
    assert client.delete(f"{CATEGORIES}/{drinks['id']}", headers=writer.headers).status_code == 204
    unit = agent_rows(db, writer.token.id)
    assert [r.action for r in unit] == ["category.delete", "transaction.update", "rule.delete", "budget.delete"]
    link_entry, rule_entry = unit[1], unit[2]

    def rule_id_precheck(statement: str) -> bool:
        # The precheck of the rule's restore: no row with that id (undo_service._exists).
        return "FROM rules" in statement and "rules.id = " in statement

    with held_after(rule_id_precheck, lambda: undo(client, jwt, link_entry.id)) as (u, _):
        db.execute(
            insert(Rule).values(
                id=rule["id"], user_id=writer.user.id, name="Reused", pattern="ree", match_type="substring", category_id=kiosk["id"]
            )
        )
        db.commit()  # nothing the undo holds blocks this: the rule's row is not one of the unit's locked rows

    assert u["response"].status_code == 409, u["response"].text
    assert u["response"].json() == {
        "detail": f"Entry {rule_entry.id} cannot be undone: the row changed since.",
        "code": "undo_conflict",
        "request_id": u["response"].headers["X-Request-ID"],
    }
    db.expire_all()
    assert db.get(Category, drinks["id"]) is None  # inserted by the undo, taken back by the rollback
    reused = db.get(Rule, rule["id"])
    assert (reused.name, reused.category_id) == ("Reused", kiosk["id"])
    assert db.get(Budget, budget["id"]) is None
    assert (txn_row(db, beer["id"]).category_id, txn_row(db, beer["id"]).status.value) == (None, "uncategorized")
    assert undo_rows(db, writer.user.id) == []
    assert [r.undone_at for r in agent_rows(db, writer.token.id)] == [None] * 4
    assert client.get(f"{CATEGORIES}/{drinks['id']}", headers=auth(jwt)).status_code == 404


def test_undo_of_a_delete_whose_hash_another_user_has_now_restores_the_row(client, make_user, db):
    """The hash is unique per user: a transaction of ANOTHER user with the same hash (the same line, imported by them)
    is no duplicate of this user's, so the restore of the deleted imported row succeeds — back with its id, its hash
    and its import job — and the other user's row stays. The same hash of the SAME user is the 409 naming the entry
    (the two tests above pin it with a re-import and a manual row); it is asserted here on the restored row, once
    the agent deleted it again and the user re-imported the line."""
    email, jwt = make_user()
    writer = fresh_agent(db, email, deleting=True)
    job = upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])
    imported = client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"][0]
    assert client.delete(f"{TXNS}/{imported['id']}", headers=writer.headers).status_code == 204
    entry = entry_by_action(db, writer.token.id, "transaction.delete")
    _, other = make_user()
    upload_csv(client, other, [["2026-01-07", "-1.00", "Supermarkt"]])
    other_row = client.get(f"{TXNS}/", headers=auth(other), params={"page_size": 200}).json()["items"][0]
    assert txn_row(db, other_row["id"]).hash == entry.before["hash"] and other_row["id"] != imported["id"]

    restored = undo(client, jwt, entry.id)

    assert restored.status_code == 200, restored.text
    assert restored.json() == {"undone": 1, "skipped": 0}
    row = txn_row(db, imported["id"])
    assert (row.id, row.user_id, row.hash, row.import_job_id) == (imported["id"], writer.user.id, entry.before["hash"], job["id"])
    assert agent_writes.capture_transaction(row) == entry.before
    other_txn = txn_row(db, other_row["id"])
    assert other_txn is not None and other_txn.user_id != writer.user.id and other_txn.hash == entry.before["hash"]
    assert len(client.get(f"{TXNS}/", headers=auth(jwt), params={"page_size": 200}).json()["items"]) == 1
    marked, = undo_rows(db, writer.user.id)

    # The same user now: the agent deletes the restored row again, the user re-imports the line, the undo answers 409.
    assert client.delete(f"{TXNS}/{imported['id']}", headers=writer.headers).status_code == 204
    second = [r for r in agent_rows(db, writer.token.id) if r.action == "transaction.delete" and r.undone_at is None]
    assert len(second) == 1 and second[0].id > entry.id
    assert upload_csv(client, jwt, [["2026-01-07", "-1.00", "Supermarkt"]])["duplicate_rows"] == 0

    refused = undo(client, jwt, second[0].id)

    assert refused.status_code == 409, refused.text
    assert refused.json() == {
        "detail": f"Entry {second[0].id} cannot be undone: a transaction with that hash exists.",
        "code": "undo_conflict",
        "request_id": refused.headers["X-Request-ID"],
    }
    assert txn_row(db, imported["id"]) is None
    assert [m.id for m in undo_rows(db, writer.user.id)] == [marked.id]
