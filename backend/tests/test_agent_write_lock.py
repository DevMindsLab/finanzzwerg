"""The writes of one token run one after another: every agent write transaction locks the token's row first (agent_writes)."""
from __future__ import annotations

import threading

import pytest
from sqlalchemy import event

from agent_helpers import REQUEST_ID, actions, agent, entries, walk_the_write_surface
from app.api.deps import AuthContext
from app.database import SessionLocal, engine
from app.models.api_token import ApiToken
from app.services import agent_writes
from app.services.limits_service import effective_limits, validate_limits
from app.services.transaction_service import transaction_service
from helpers import API, auth, list_transactions

TXNS = f"{API}/transactions"
# Seconds. Every wait fails the test when it passes, instead of hanging.
TIMEOUT = 10.0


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


def _is_count(statement: str) -> bool:
    """check_daily_writes counting the token's rows of the day."""
    return "count(" in statement and "FROM audit_log" in statement


def _is_lock(statement: str) -> bool:
    """The token's row locked for the rest of the transaction."""
    return "FROM api_tokens" in statement and "FOR UPDATE" in statement


class Rendezvous:
    """Holds request A between its count and its write; reports when request B has come as far as it can.

    Hooks on the engine's cursors, so both points are real moments of SQL: A is held right after its
    count returned (it saw `used` = 0 and passed), and B has arrived once it has counted too (the
    race, on code without the lock) or is about to lock the token's row (with the lock: it blocks
    there inside PostgreSQL until A has committed, so it can report nothing after that point).
    """

    def __init__(self) -> None:
        self.a_counted = threading.Event()
        self.b_arrived = threading.Event()
        self.release_a = threading.Event()
        self._counts = 0
        self._mutex = threading.Lock()

    def before_cursor_execute(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if self.a_counted.is_set() and not self.release_a.is_set() and _is_lock(statement):
            self.b_arrived.set()

    def after_cursor_execute(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if not _is_count(statement):
            return
        with self._mutex:
            self._counts += 1
            first = self._counts == 1
        if not first:
            self.b_arrived.set()  # B counted while A is still uncommitted: both saw the same `used`
            return
        self.a_counted.set()
        if not self.release_a.wait(TIMEOUT):
            raise RuntimeError("request A was never released between its count and its write")


def _request_in_thread(call):
    """Runs `call` (one TestClient request) in its own thread: the thread and the dict that receives its response."""
    outcome: dict = {}

    def run() -> None:
        outcome["response"] = call()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def test_two_writes_of_one_token_run_one_after_another(client, make_user, db):
    """daily_writes = 1 and two writes at once. Without the lock both count 0 used, both pass, two rows."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 1})
    first = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()
    second = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(date="2026-01-06")).json()
    rendezvous = Rendezvous()
    event.listen(engine, "before_cursor_execute", rendezvous.before_cursor_execute)
    event.listen(engine, "after_cursor_execute", rendezvous.after_cursor_execute)
    try:
        a_thread, a = _request_in_thread(lambda: client.patch(f"{TXNS}/{first['id']}", headers=writer.headers, json={"description": "Tea"}))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        # A has counted (used = 0) and is held before its write. B starts now.
        b_thread, b = _request_in_thread(lambda: client.patch(f"{TXNS}/{second['id']}", headers=writer.headers, json={"description": "Cake"}))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached its count or the token's row lock"
        finally:
            # With the lock B is blocked in the database and cannot answer before A commits: let A go without waiting for B.
            rendezvous.release_a.set()
        a_thread.join(TIMEOUT)
        b_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"
    finally:
        rendezvous.release_a.set()
        event.remove(engine, "before_cursor_execute", rendezvous.before_cursor_execute)
        event.remove(engine, "after_cursor_execute", rendezvous.after_cursor_execute)

    statuses = sorted((outcome["response"].status_code for outcome in (a, b)))
    assert statuses == [200, 422], (a["response"].text, b["response"].text)  # both 200 without the lock: the limit was exceeded
    refused = next(outcome["response"] for outcome in (a, b) if outcome["response"].status_code == 422)
    assert refused.json() == {"detail": "Limit 'daily_writes'.", "code": "limit_exceeded", "request_id": REQUEST_ID}
    assert actions(db, writer.token.id) == ["transaction.update"]
    entry, = entries(db, writer.token.id)
    # The row belongs to the one write that went through; the refused transaction is untouched.
    by_id = {t["id"]: t for t in list_transactions(client, jwt)}
    assert [str(t["id"]) for t in by_id.values() if t["description"] != "Coffee"] == [entry.resource_id]
    assert by_id[first["id"]]["description"] != by_id[second["id"]]["description"]


def _lock_is_free(db, token_id: int) -> None:
    """Takes the row's lock with NOWAIT and lets go at once: a transaction that still holds it makes this raise, not wait."""
    db.rollback()
    db.query(ApiToken).filter(ApiToken.id == token_id).with_for_update(nowait=True).one()
    db.rollback()


def test_a_write_that_fails_or_is_refused_releases_the_lock_and_counts_nothing(client, make_user, db, monkeypatch):
    """Every way out of an agent write transaction before its commit rolls back, which lets the next write of the token through."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 1})  # allow_delete stays false
    txn = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()
    real = transaction_service.create_manual

    def gone_after_flush(session, data, user_id):
        real(session, data, user_id)  # written and flushed, like a service would
        raise RuntimeError("connection lost before the commit")

    monkeypatch.setattr(transaction_service, "create_manual", gone_after_flush)

    for response, status in [
        (client.post(f"{TXNS}/", headers=writer.headers, json=_payload(date="2026-01-06")), 500),  # failed after the flush
        (client.delete(f"{TXNS}/{txn['id']}", headers=writer.headers), 422),  # refused by allow_delete
        (client.patch(f"{TXNS}/999999", headers=writer.headers, json={"description": "Tea"}), 404),  # nothing to write
    ]:
        assert response.status_code == status, response.text
        _lock_is_free(db, writer.token.id)

    # None of that counted: the one write of the day still goes through.
    assert client.patch(f"{TXNS}/{txn['id']}", headers=writer.headers, json={"description": "Tea"}).status_code == 200
    assert actions(db, writer.token.id) == ["transaction.update"]


def test_the_limits_are_read_under_the_lock(client, make_user, db):
    """The row `verify` loaded is not what the judgment runs on: `lock_token` reads the row it locks as it is committed now."""
    email, _ = make_user()
    writer = agent(db, email, limits={"daily_writes": 5})
    ctx = AuthContext(user=writer.user, actor="agent", token_id=writer.token.id, scopes=frozenset({"read"}))
    with SessionLocal() as request:
        loaded = request.get(ApiToken, writer.token.id)  # in the request's session, as verify leaves it
        assert loaded is not None and loaded.limits == {"daily_writes": 5}

        writer.token.limits = validate_limits({"daily_writes": 0})  # the user lowers the limit meanwhile
        db.commit()

        assert agent_writes.lock_token(request, ctx) is loaded  # the same instance, read afresh under the lock
        assert loaded.limits == {"daily_writes": 0}
        assert effective_limits(agent_writes.agent_token(request, ctx))["daily_writes"] == 0
        request.rollback()


def test_every_agent_write_locks_the_token_before_its_first_count(client, make_user, db):
    """The whole write surface: each request locks the token's row first and counts after that, the bulk and import paths included."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        walk_the_write_surface(client, writer.headers, jwt)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    # Kept are only the locks and the counts: every request shows "lock, count" — 20 requests over the 19 endpoints.
    sequence = ["lock" if _is_lock(s) else "count" for s in statements if _is_lock(s) or _is_count(s)]
    assert sequence == ["lock", "count"] * 20, sequence
