"""The writes of one token run one after another: every agent write transaction locks the token's row first (agent_writes)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, update

from agent_helpers import REQUEST_ID, actions, agent, entries, walk_the_write_surface
from app.api.deps import AuthContext
from app.database import SessionLocal, engine
from app.models.api_token import ApiToken
from app.models.audit_log import AuditLog
from app.models.user import User
from app.services import agent_writes
from app.services.limits_service import effective_limits, validate_limits
from app.services.transaction_service import transaction_service
from conftest import PASSWORD
from helpers import API, auth, create_category, list_transactions
from lock_helpers import TIMEOUT, a_held_after_its_count, is_count, is_lock, lock_held, lock_is_free, request_in_thread, wait_for_lock_waiters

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


def test_two_writes_of_one_token_run_one_after_another(client, make_user, db):
    """daily_writes = 1 and two writes at once. Without the lock both count 0 used, both pass, two rows."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 1})
    first = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()
    second = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(date="2026-01-06")).json()
    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: client.patch(f"{TXNS}/{first['id']}", headers=writer.headers, json={"description": "Tea"}))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        # A has counted (used = 0) and is held before its write. B starts now.
        b_thread, b = request_in_thread(lambda: client.patch(f"{TXNS}/{second['id']}", headers=writer.headers, json={"description": "Cake"}))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached its count or the token's row lock"
        finally:
            # With the lock B is blocked in the database and cannot answer before A commits: let A go without waiting for B.
            rendezvous.release_a.set()
        a_thread.join(TIMEOUT)
        b_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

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
        lock_is_free(db, writer.token.id)

    # None of that counted: the one write of the day still goes through.
    assert client.patch(f"{TXNS}/{txn['id']}", headers=writer.headers, json={"description": "Tea"}).status_code == 200
    assert actions(db, writer.token.id) == ["transaction.update"]


def test_a_failed_write_releases_the_lock_while_its_session_stays_open(client, make_user, db):
    """The rollback is what lets the next write in, not the session's close: get_db closes a request's session only
    after its response, so here the first session is kept open past the failure and a second session still gets the lock."""
    email, _ = make_user()
    writer = agent(db, email)
    ctx = AuthContext(user=writer.user, actor="agent", token_id=writer.token.id, scopes=frozenset({"read"}))
    first = SessionLocal()
    try:
        with pytest.raises(RuntimeError, match="lost before the commit"):
            with agent_writes.agent_transaction(first, ctx):
                raise RuntimeError("lost before the commit")

        with SessionLocal() as second:
            second.query(ApiToken).filter(ApiToken.id == writer.token.id).with_for_update(nowait=True).one()
        assert not first.in_transaction()  # ended by the rollback, not left open until the session closes
    finally:
        first.close()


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


# ── What became of the token while the write waited ──────────────────────────


def _revoke(client, jwt, token):
    """The user revokes the token (DELETE /tokens/{id}): its UPDATE waits for the lock."""
    return client.delete(f"{API}/tokens/{token.id}", headers=auth(jwt))


def _delete_account(client, jwt, token):
    """The user deletes the account: its token rows go with it."""
    return client.request("DELETE", f"{API}/auth/me", headers=auth(jwt), json={"password": PASSWORD})


def _change(**columns):
    """A change to the token row on another connection: each value is evaluated when the statement runs."""

    def apply(client, jwt, token):
        with SessionLocal() as session:
            session.execute(update(ApiToken).where(ApiToken.id == token.id).values(**{name: value() for name, value in columns.items()}))
            session.commit()

    return apply


def _expire(client, jwt, token):
    _change(expires_at=lambda: datetime.now(timezone.utc) - timedelta(seconds=1))(client, jwt, token)


def _tamper(client, jwt, token):
    _change(scopes=lambda: "read")(client, jwt, token)  # not the list of strings `normalize_scopes` writes


def _pause(client, jwt, token):
    _change(paused_at=lambda: datetime.now(timezone.utc))(client, jwt, token)


MEANWHILE = pytest.mark.parametrize(
    ("meanwhile", "detail", "account_gone"),
    [
        pytest.param(_revoke, "Invalid or revoked token.", False, id="revoked"),
        pytest.param(_expire, "Invalid or revoked token.", False, id="expired"),
        pytest.param(_tamper, "Invalid or revoked token.", False, id="scopes-tampered"),
        pytest.param(_pause, "Token is paused.", False, id="paused"),
        pytest.param(_delete_account, "Invalid or revoked token.", True, id="account-deleted"),
    ],
)


@MEANWHILE
def test_a_token_that_stopped_being_valid_while_its_write_waited_is_refused_under_the_lock(
    client, make_user, db, meanwhile, detail, account_gone
):
    """The user's change to the token is queued for the row before the agent's write arrives — both wait for a holder —
    so PostgreSQL hands the write the row only after the change is committed. The write was authenticated while the
    token was still valid; under the lock it is judged again, by the rules of the auth path (app.api.deps), and answers
    that path's 401: nothing written, nothing counted."""
    email, jwt = make_user()
    writer = agent(db, email)
    txn = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()
    assert client.get(f"{API}/categories/", headers=writer.headers).status_code == 200  # last_used_at is fresh now

    with lock_held(writer.token.id):
        user_thread, user = request_in_thread(lambda: meanwhile(client, jwt, writer.token))
        wait_for_lock_waiters(1)  # the user's change waits for the lock before the write arrives
        write_thread, write = request_in_thread(lambda: client.patch(f"{TXNS}/{txn['id']}", headers=writer.headers, json={"description": "Tea"}))
        wait_for_lock_waiters(2)  # the write waits behind it
    user_thread.join(TIMEOUT)
    write_thread.join(TIMEOUT)
    assert not user_thread.is_alive() and not write_thread.is_alive(), "a request did not finish"

    response = write["response"]
    assert response.status_code == 401, response.text
    assert response.json() == {"detail": detail}
    assert response.headers["www-authenticate"] == "Bearer"
    assert actions(db, writer.token.id) == []  # nothing written, so nothing counted
    if account_gone:
        assert user["response"].status_code == 204, user["response"].text
        assert client.get(f"{API}/auth/me", headers=auth(jwt)).status_code == 401
    else:
        assert [t["description"] for t in list_transactions(client, jwt)] == ["Coffee"]


def test_account_deletion_does_not_deadlock_with_a_write_in_flight(client, make_user, db):
    """The user deletes the account while a write of their token is in flight (held between its count and its write).
    Both take the token's row first and the data rows after (auth_service.delete_account, agent_writes), so the
    deletion waits for the write, the write commits, and the deletion removes what it wrote with everything else:
    204 and 204, nobody aborted by a deadlock. (Had the deletion reached the token row while holding the data rows,
    which it did before, each waited for the other.) The other acceptable order — the deletion first, the write then
    finds the token gone — is pinned by the account-deleted case above."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    user_id = writer.user.id
    txn = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()
    assert client.get(f"{API}/categories/", headers=writer.headers).status_code == 200  # last_used_at is fresh

    with a_held_after_its_count() as rendezvous:
        write_thread, write = request_in_thread(lambda: client.delete(f"{TXNS}/{txn['id']}", headers=writer.headers))
        assert rendezvous.a_counted.wait(TIMEOUT), "the write never reached its count"
        deletion_thread, deletion = request_in_thread(
            lambda: client.request("DELETE", f"{API}/auth/me", headers=auth(jwt), json={"password": PASSWORD})
        )
        try:
            wait_for_lock_waiters(1)  # the deletion waits for the write's lock on the token's row
        finally:
            rendezvous.release_a.set()
        write_thread.join(TIMEOUT)
        deletion_thread.join(TIMEOUT)
        assert not write_thread.is_alive() and not deletion_thread.is_alive(), "a request did not finish"

    assert write["response"].status_code == 204, write["response"].text
    assert deletion["response"].status_code == 204, deletion["response"].text
    # The account is gone, with the row the write deleted and the entry it wrote.
    assert client.get(f"{API}/auth/me", headers=auth(jwt)).status_code == 401
    db.expire_all()
    assert db.query(User).filter(User.email == email).count() == 0
    assert db.query(AuditLog).filter(AuditLog.user_id == user_id).count() == 0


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
    sequence = ["lock" if is_lock(s) else "count" for s in statements if is_lock(s) or is_count(s)]
    assert sequence == ["lock", "count"] * 20, sequence


def _table_of(statement: str) -> str:
    """The table a lock or a write statement names: the one a lock or a DELETE reads from, or the one INSERT or UPDATE writes."""
    normalised = " ".join(statement.split())
    verb, _, rest = normalised.partition(" ")
    if verb == "INSERT":
        return rest.split(" ")[1].split("(")[0]
    if verb == "UPDATE":
        return rest.split(" ")[0]
    return rest.split(" FROM ")[1].split(" ")[0]


def _data_locks(statements: list[str]) -> list[tuple[int, str]]:
    """The explicit row locks on data rows (the token's row left out), with their place among the statements."""
    return [(i, _table_of(s)) for i, s in enumerate(statements) if "FOR UPDATE" in s and "api_tokens" not in s]


def _first_write(statements: list[str], tables: set[str] | None = None) -> int:
    """The first INSERT, UPDATE or DELETE on a data row (the token's last_used_at refresh is not one) — on one of
    `tables` when given. Past the end for a request that writes nothing."""
    return next(
        (
            i
            for i, s in enumerate(statements)
            if s.lstrip().startswith(("INSERT", "UPDATE", "DELETE"))
            and _table_of(s) != "api_tokens"
            and (tables is None or _table_of(s) in tables)
        ),
        len(statements),
    )


def test_a_write_that_reaches_several_tables_locks_them_in_the_lock_order_before_its_first_write(client, make_user, db):
    """One lock order (services/lock_order.py): transactions, rules, budgets, csv_presets, categories. Every write
    that touches rows of several tables — a rule create or update with its apply, an apply, a bulk categorize, a
    category delete with its fan-out — first locks the rows of each table it may change through `lock_rows`: one
    statement per table, ascending by id, the tables in the order. An agent's request is one transaction, so
    all of its locks come before its first write (a rule create locks the transactions before the rule's INSERT,
    whose category gets the database's key-share lock); a user's rule create commits the rule on its own before
    the apply, which locks before it writes. The token's row stays the first lock of an agent's request.

    Before: a rule update locked the rule first and the transactions then (the deadlock of the undo review), and
    the others took their rows one statement at a time."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")

    def inbox(description: str) -> dict:
        return client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(description=description)).json()

    def full_category(name: str) -> dict:
        """A category with a rule, a budget and a linked transaction: what its delete reaches."""
        category = create_category(client, jwt, name)
        assert client.post(f"{API}/rules/", headers=auth(jwt), json={"name": f"rule {name}", "pattern": "zzz", "category_id": category["id"]}).status_code == 201
        assert client.post(f"{API}/budgets/", headers=auth(jwt), json={"category_id": category["id"], "amount": "100.00"}).status_code == 201
        assert client.post(f"{TXNS}/", headers=auth(jwt), json=_payload(category_id=category["id"])).status_code == 201
        return category

    spare, theirs = full_category("Spare"), full_category("Theirs")
    aof = [inbox("Aof one"), inbox("Aof two")]
    uof = [inbox("Uof one"), inbox("Uof two")]
    made: dict[str, int] = {}

    def user_apply_all() -> tuple[str, str, dict]:
        # One row left its category since the rule was created: the apply moves it back, so the request writes.
        assert client.patch(f"{TXNS}/{uof[0]['id']}", headers=auth(jwt), json={"category_id": theirs["id"]}).status_code == 200
        return "POST", f"{API}/rules/apply", {"params": {"apply_mode": "all"}}

    # (actor, label, the request — anything it sets up first is done before the statements are recorded —, the
    # tables it locks in order, the key the created rule's id is kept under)
    cases = [
        ("agent", "create a rule, apply inbox", lambda: ("POST", f"{API}/rules/", {"json": {"name": "agent rule", "pattern": "Aof", "category_id": food["id"]}}), ["transactions"], "agent"),
        ("user", "create a rule, apply inbox", lambda: ("POST", f"{API}/rules/", {"json": {"name": "user rule", "pattern": "Uof", "category_id": food["id"]}}), ["transactions"], "user"),
        ("agent", "update a rule, apply all", lambda: ("PATCH", f"{API}/rules/{made['agent']}", {"json": {"category_id": spare["id"]}, "params": {"apply_mode": "all"}}), ["transactions"], None),
        ("user", "apply all", user_apply_all, ["transactions"], None),
        ("agent", "bulk categorize", lambda: ("POST", f"{TXNS}/bulk-categorize", {"json": {"transaction_ids": [t["id"] for t in aof], "category_id": food["id"]}}), ["transactions"], None),
        ("user", "bulk categorize", lambda: ("POST", f"{TXNS}/bulk-categorize", {"json": {"transaction_ids": [t["id"] for t in uof], "category_id": food["id"]}}), ["transactions"], None),
        ("agent", "delete a category", lambda: ("DELETE", f"{API}/categories/{spare['id']}", {}), ["transactions", "rules", "budgets", "categories"], None),
        ("user", "delete a category", lambda: ("DELETE", f"{API}/categories/{theirs['id']}", {}), ["transactions", "rules", "budgets", "categories"], None),
    ]
    for actor, label, request, tables, keep in cases:
        method, path, kwargs = request()
        statements: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany) -> None:
            statements.append(" ".join(statement.split()))

        event.listen(engine, "before_cursor_execute", record)
        try:
            response = client.request(method, path, headers=writer.headers if actor == "agent" else auth(jwt), **kwargs)
        finally:
            event.remove(engine, "before_cursor_execute", record)

        assert response.status_code in (200, 201, 204), (label, response.text)
        if keep is not None:
            made[keep] = response.json()["id"]
        locks = _data_locks(statements)
        assert [table for _, table in locks] == tables, (label, [table for _, table in locks], statements)
        for i, table in locks:
            assert statements[i].endswith(f"ORDER BY {table}.id FOR UPDATE"), (actor, label, statements[i])
        # An agent's request holds every lock before any of its writes; a user's before the first write of a table it locks.
        assert max(i for i, _ in locks) < _first_write(statements, None if actor == "agent" else set(tables)), (actor, label, statements)
        if actor == "agent":
            # The token's row is the first lock of the request (after the auth path's reads and its last_used_at refresh).
            first_lock = next(i for i, statement in enumerate(statements) if "FOR UPDATE" in statement)
            assert "api_tokens" in statements[first_lock], (label, statements[first_lock])
