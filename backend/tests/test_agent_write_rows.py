"""The row an agent write touches is read under the token's row lock, as it is committed when the write is serialized:
limits and before-states judge the predecessor's result, and a row the user removed meanwhile is a 404, not a
delete that writes a row for something its transaction did not do."""
from __future__ import annotations

import pytest
from sqlalchemy import event

from agent_helpers import REQUEST_ID, actions, agent, entries
from app.database import engine
from app.services.category_service import category_service
from helpers import API, auth, create_category
from lock_helpers import TIMEOUT, a_held_after_its_count, is_lock, lock_held, request_in_thread, wait_for_lock_waiters
from undo_helpers import held_after

BUDGETS = f"{API}/budgets"
PRESETS = f"{API}/presets"
CATEGORIES = f"{API}/categories"


@pytest.fixture
def db():
    from app.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _budget(client, jwt, category_id: int, amount: str) -> dict:
    response = client.post(f"{BUDGETS}/", headers=auth(jwt), json={"category_id": category_id, "amount": amount})
    assert response.status_code == 201, response.text
    return response.json()


def _amounts(rows) -> list[tuple]:
    return [(row.action, row.before["amount"], row.after["amount"]) for row in rows]


# ── Budgets ──────────────────────────────────────────────────────────────────


def test_a_budget_update_records_the_amount_its_predecessor_committed(client, make_user, db):
    """Two overlapping updates of one token, A held after its count while B arrives: B is serialized after A and its
    entry starts from A's result (80.00), not from the 100.00 the request read before it waited for the lock."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"budget_max_change_pct": None, "budget_max_change_abs": None})
    food = create_category(client, jwt, "Food")
    budget = _budget(client, jwt, food["id"], "100.00")

    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: client.put(f"{BUDGETS}/{budget['id']}", headers=writer.headers, json={"amount": "80.00"}))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        b_thread, b = request_in_thread(lambda: client.put(f"{BUDGETS}/{budget['id']}", headers=writer.headers, json={"amount": "97.00"}))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached the token's row lock"
        finally:
            rendezvous.release_a.set()
        a_thread.join(TIMEOUT)
        b_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

    assert [outcome["response"].status_code for outcome in (a, b)] == [200, 200], [outcome["response"].text for outcome in (a, b)]
    assert client.get(f"{BUDGETS}/", headers=auth(jwt)).json()[0]["amount"] == "97.00"
    assert _amounts(entries(db, writer.token.id)) == [("budget.update", "100.00", "80.00"), ("budget.update", "80.00", "97.00")]


def test_a_budget_change_is_judged_against_the_amount_its_predecessor_committed(client, make_user, db):
    """The same overlap under the percentage limit alone: 80 → 97 is over 20 % and refused in sequence, and is over
    it under the lock too — judged against 80, not against the 100.00 the request read before it waited (3 %)."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"budget_max_change_abs": None})
    food = create_category(client, jwt, "Food")
    budget = _budget(client, jwt, food["id"], "100.00")

    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: client.put(f"{BUDGETS}/{budget['id']}", headers=writer.headers, json={"amount": "80.00"}))  # 20 %: at the limit
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        b_thread, b = request_in_thread(lambda: client.put(f"{BUDGETS}/{budget['id']}", headers=writer.headers, json={"amount": "97.00"}))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached the token's row lock"
        finally:
            rendezvous.release_a.set()
        a_thread.join(TIMEOUT)
        b_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

    assert a["response"].status_code == 200, a["response"].text
    assert b["response"].status_code == 422, b["response"].text
    assert b["response"].json() == {"detail": "Limit 'budget_max_change_pct'.", "code": "limit_exceeded", "request_id": REQUEST_ID}
    assert client.get(f"{BUDGETS}/", headers=auth(jwt)).json()[0]["amount"] == "80.00"
    assert _amounts(entries(db, writer.token.id)) == [("budget.update", "100.00", "80.00")]


# ── Presets ──────────────────────────────────────────────────────────────────


def test_a_preset_update_records_the_preset_its_predecessor_committed(client, make_user, db):
    """A renames the preset while B waits for the lock: B's entry starts from A's name (sparkasse), and its after-state
    is the row as committed — not the copy the request read before it waited, which still said bank."""
    email, jwt = make_user()
    writer = agent(db, email)
    created = client.post(f"{PRESETS}/", headers=auth(jwt), json={"name": "bank", "profile": {}}).json()

    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: client.put(f"{PRESETS}/{created['id']}", headers=writer.headers, json={"name": "sparkasse"}))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        b_thread, b = request_in_thread(lambda: client.put(f"{PRESETS}/{created['id']}", headers=writer.headers, json={"profile": {"delimiter": ";"}}))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached the token's row lock"
        finally:
            rendezvous.release_a.set()
        a_thread.join(TIMEOUT)
        b_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

    assert [outcome["response"].status_code for outcome in (a, b)] == [200, 200], [outcome["response"].text for outcome in (a, b)]
    renamed = {"name": "sparkasse", "profile": created["profile"], "is_default": False}
    reseparated = {**renamed, "profile": {**created["profile"], "delimiter": ";"}}
    first, second = entries(db, writer.token.id)
    assert (first.action, first.before, first.after) == ("preset.update", {**renamed, "name": "bank"}, renamed)
    assert (second.action, second.before, second.after) == ("preset.update", renamed, reseparated)
    assert b["response"].json()["name"] == "sparkasse"
    stored = client.get(f"{PRESETS}/", headers=auth(jwt)).json()
    assert [(p["name"], p["profile"]["delimiter"]) for p in stored] == [("sparkasse", ";")]


# ── Categories ───────────────────────────────────────────────────────────────


def test_a_category_the_user_deleted_meanwhile_answers_404_and_writes_no_row(client, make_user, db):
    """The agent's delete waits for the lock; the user deletes the category meanwhile. Once the write is serialized the
    category is gone: 404, and no category.delete row for a delete this transaction did not perform."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")
    assert client.get(f"{CATEGORIES}/", headers=writer.headers).status_code == 200  # last_used_at is fresh: the next request of the token waits at the lock, not at verify's refresh

    with lock_held(writer.token.id):
        thread, outcome = request_in_thread(lambda: client.delete(f"{CATEGORIES}/{food['id']}", headers=writer.headers))
        wait_for_lock_waiters(1)  # the agent's delete waits for the token's row lock, its lookup done
        assert client.delete(f"{CATEGORIES}/{food['id']}", headers=auth(jwt)).status_code == 204  # the user is first
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the agent's delete did not finish"

    response = outcome["response"]
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Category not found."}
    assert actions(db, writer.token.id) == []


def test_a_category_delete_that_deleted_nothing_answers_404_and_writes_no_row(client, make_user, db, monkeypatch):
    """The service's False is honoured — 404, no row, the category stays. The case this test used to force — the
    category there under the agent's lookup and gone by the service's delete, the user faster in between — cannot
    occur anymore: the agent's delete locks the tree before it captures anything (lock_order.py), so a user's
    delete arriving meanwhile waits for it (the test below). The False is injected where the service would report
    it."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")
    monkeypatch.setattr(category_service, "delete", lambda *args, **kwargs: False)

    response = client.delete(f"{CATEGORIES}/{food['id']}", headers=writer.headers)

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Category not found."}
    assert actions(db, writer.token.id) == []
    assert [c["id"] for c in client.get(f"{CATEGORIES}/", headers=auth(jwt)).json() if c["id"] == food["id"]] == [food["id"]]


def test_a_user_s_category_delete_arriving_while_the_agent_s_delete_holds_the_tree_waits_for_it(client, make_user, db):
    """The agent's delete holds the tree (held right after its lock on the category); the user's delete of the same
    category arrives and waits for that lock instead of slipping in between the agent's captures and its delete —
    the window that left a stale before-state in the audit rows. The agent commits (204, one category.delete row),
    the user's delete then finds nothing and answers 204 like any delete of a missing category: no deadlock, the
    category gone once."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")
    assert client.get(f"{CATEGORIES}/", headers=writer.headers).status_code == 200  # last_used_at is fresh

    with held_after(lambda statement: "FROM categories" in statement and "FOR UPDATE" in statement, lambda: client.delete(f"{CATEGORIES}/{food['id']}", headers=writer.headers)) as (agent_outcome, join):
        user_thread, user = request_in_thread(lambda: client.delete(f"{CATEGORIES}/{food['id']}", headers=auth(jwt)))
        join(user_thread)
        wait_for_lock_waiters(1)  # the user's delete waits for the agent's lock on the category
        assert "response" not in user, "the user's delete slipped past the agent's locks"
    assert not user_thread.is_alive(), "the user's delete did not finish"

    assert agent_outcome["response"].status_code == 204, agent_outcome["response"].text
    assert user["response"].status_code == 204, user["response"].text
    assert actions(db, writer.token.id) == ["category.delete"]
    assert [c["id"] for c in client.get(f"{CATEGORIES}/", headers=auth(jwt)).json() if c["id"] == food["id"]] == []


# ── Every write with an id, in sequence ──────────────────────────────────────

# (method, path, body, the table of the row the write touches). Bodies leave out what is looked up before the
# transaction on purpose (a category id, a name): those reads are about other rows.
WITH_AN_ID = [
    ("PATCH", f"{API}/transactions/{{txn}}", {"description": "Tea"}, "transactions"),
    ("POST", f"{API}/transactions/{{txn}}/categorize", {"category_id": "{food}"}, "transactions"),
    ("DELETE", f"{API}/transactions/{{txn}}", None, "transactions"),
    ("PATCH", f"{API}/rules/{{rule}}", {"pattern": "cof"}, "rules"),
    ("DELETE", f"{API}/rules/{{rule}}", None, "rules"),
    ("PATCH", f"{API}/categories/{{spare}}", {"color": "#00ff00"}, "categories"),
    ("DELETE", f"{API}/categories/{{spare}}", None, "categories"),
    ("PUT", f"{API}/budgets/{{budget}}", {"amount": "150.00"}, "budgets"),
    ("DELETE", f"{API}/budgets/{{budget}}", None, "budgets"),
    ("PUT", f"{API}/presets/{{preset}}", {"name": "other"}, "csv_presets"),
    ("DELETE", f"{API}/presets/{{preset}}", None, "csv_presets"),
]


def _filled(value, ids: dict):
    """The body with its `{name}` placeholders filled from `ids`, at any depth."""
    if isinstance(value, str):
        return value.format(**ids)
    if isinstance(value, dict):
        return {key: _filled(item, ids) for key, item in value.items()}
    return value


def test_every_agent_write_with_an_id_reads_its_row_after_the_lock(client, make_user, db):
    """The whole surface of writes to one row, one request at a time: no statement touches the row's table before the
    token's row is locked, so what the write judges and records is the row as committed when it is serialized."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")
    ids = {
        "food": food["id"],
        "txn": client.post(f"{API}/transactions/", headers=auth(jwt), json={"date": "2026-01-05", "amount": "-12.50", "description": "Coffee"}).json()["id"],
        "rule": client.post(f"{API}/rules/", headers=auth(jwt), json={"name": "r", "pattern": "zzz", "category_id": food["id"]}).json()["id"],
        "spare": create_category(client, jwt, "Spare")["id"],
        "budget": _budget(client, jwt, food["id"], "100.00")["id"],
        "preset": client.post(f"{PRESETS}/", headers=auth(jwt), json={"name": "bank", "profile": {}}).json()["id"],
    }

    reads_before_the_lock: dict[str, list[str]] = {}
    for method, path, body, table in WITH_AN_ID:
        statements: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany) -> None:
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            response = client.request(method, path.format(**ids), headers=writer.headers, json=_filled(body, ids))
        finally:
            event.remove(engine, "before_cursor_execute", record)

        assert response.status_code in (200, 204), (method, path, response.text)
        assert any(is_lock(statement) for statement in statements), (method, path, statements)
        lock_at = next(i for i, statement in enumerate(statements) if is_lock(statement))
        early = [statement for statement in statements[:lock_at] if f"FROM {table}" in statement]
        if early:
            reads_before_the_lock[f"{method} {path}"] = early

    # One entry per request that read its row before the lock.
    assert reads_before_the_lock == {}, "read before the lock: " + ", ".join(sorted(reads_before_the_lock))

