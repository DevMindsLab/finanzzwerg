"""The Idempotency-Key of an agent's write: the key's value, the row its transaction claims, the answer stored after the
route answered, and what a retry gets (idempotency_service, agent_writes.agent_transaction, the middleware in app.main)."""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

from agent_helpers import REQUEST_ID, actions, agent
from helpers import API, auth, create_category, list_transactions
from idem_helpers import (
    HEADER,
    JSON,
    KEY,
    clock,
    hash_of,
    keys,
    multipart,
    post_body,
    response_less_row,
    stored_response,
    with_key,
)
from lock_helpers import TIMEOUT, a_held_after_its_count, request_in_thread

from app.services.idempotency_service import IdempotencyService
from app.services.rate_limit_service import RateLimiter
from app.services.transaction_service import transaction_service

TXNS = f"{API}/transactions"
CATS = f"{API}/categories"
IMPORTS = f"{API}/imports/upload"
CSV = b"date,amount,description\r\n2026-01-07,-1.00,Supermarkt\r\n"
INVALID_KEY_DETAIL = "Idempotency-Key must be 1 to 128 printable ASCII characters (33 to 126)."
CONFLICT_DETAIL = "Idempotency-Key was already used for another request."
IN_PROGRESS_DETAIL = "A request with this Idempotency-Key is still in progress."
REPLAYED = "Idempotent-Replayed"
PRINTABLE_ASCII = "".join(chr(code) for code in range(33, 127))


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


def _body(**overrides) -> bytes:
    return json.dumps(_payload(**overrides)).encode()


def _names(client, jwt: str, collection: str) -> list[str]:
    return [row["name"] for row in client.get(f"{API}/{collection}/", headers=auth(jwt)).json()]


# ── The hash of the request ─────────────────────────────────────────────────


def test_the_request_hash_is_64_hex_characters_over_method_path_query_and_body():
    """Each of the four parts alone changes the hash; the value is sha256 in hex."""
    import re

    from app.services.idempotency_service import request_hash

    base = request_hash("POST", "/api/v1/transactions/", b"a=1", b'{"a": 1}')

    assert re.fullmatch(r"[0-9a-f]{64}", base)
    assert request_hash("PATCH", "/api/v1/transactions/", b"a=1", b'{"a": 1}') != base
    assert request_hash("POST", "/api/v1/categories/", b"a=1", b'{"a": 1}') != base
    assert request_hash("POST", "/api/v1/transactions/", b"a=2", b'{"a": 1}') != base
    assert request_hash("POST", "/api/v1/transactions/", b"", b'{"a": 1}') != base
    assert request_hash("POST", "/api/v1/transactions/", b"a=1", b'{"a": 2}') != base
    assert request_hash("POST", "/api/v1/transactions/", b"a=1", b'{"a": 1}') == base


# ── A stored answer ──────────────────────────────────────────────────────────


def test_the_stored_answer_is_replayed_with_the_header_and_nothing_is_written_again(client, make_user, db):
    """A row with a stored answer and the hash of this request: the request answers that status and that JSON with
    `Idempotent-Replayed: true` and its own request id, and makes neither a change nor an audit row."""
    email, jwt = make_user()
    writer = agent(db, email)
    body = _body()
    answer = {"id": 41, "description": "Coffee", "amount": "-12.50", "from": "the stored answer"}
    stored = stored_response(db, writer, path=f"{TXNS}/", body=body, status=201, response=answer)

    response = post_body(client, f"{TXNS}/", body, with_key(writer.headers))

    assert response.status_code == 201, response.text
    assert response.json() == answer
    assert response.headers[REPLAYED] == "true"
    assert response.headers["X-Request-ID"] == REQUEST_ID
    assert list_transactions(client, jwt) == []
    assert actions(db, writer.token.id) == []
    assert [(row.id, row.response_status, row.response_body) for row in keys(db)] == [(stored.id, 201, answer)]


@pytest.mark.parametrize(
    ("rows", "method", "path", "body"),
    [
        pytest.param("stored", "POST", f"{CATS}/", b'{"name": "Zebra"}', id="another-body"),
        pytest.param("stored", "PATCH", f"{CATS}/999999", b'{"name": "Spare"}', id="another-path"),
        pytest.param("stored", "POST", f"{CATS}/?retry=1", b'{"name": "Spare"}', id="another-query-string"),
        pytest.param("answer-less", "POST", f"{CATS}/", b'{"name": "Zebra"}', id="answer-less-row-another-hash"),
    ],
)
def test_the_same_key_for_another_request_answers_idempotency_conflict(client, make_user, db, rows, method, path, body):
    """The key is bound to one request: another body, path or query string answers 422 `idempotency_conflict`, whether
    the row holds its answer yet or not. Nothing changes, and the row stays as it was. (The routes themselves would
    take these requests: the name is free, and a missing id is looked up inside the transaction, after the key.)"""
    email, jwt = make_user()
    writer = agent(db, email)
    now = datetime.now(timezone.utc)
    seeded = {"name": "Spare"}
    if rows == "stored":
        row = stored_response(db, writer, path=f"{CATS}/", body=b'{"name": "Spare"}', status=201, response=seeded)
    else:
        row = response_less_row(db, writer, path=f"{CATS}/", body=b'{"name": "Spare"}', created_at=now)
    before = (row.id, row.request_hash, row.response_status, row.response_body, row.created_at)

    response = client.request(method, path, headers={**with_key(writer.headers), **JSON}, content=body)

    assert response.status_code == 422, response.text
    assert response.json() == {"detail": CONFLICT_DETAIL, "code": "idempotency_conflict", "request_id": REQUEST_ID}
    assert REPLAYED not in response.headers
    names = _names(client, jwt, "categories")
    assert "Spare" not in names and "Zebra" not in names
    assert actions(db, writer.token.id) == []
    after = keys(db)
    assert [(r.id, r.request_hash, r.response_status, r.response_body, r.created_at) for r in after] == [before]


# ── The answer is stored after the route answered ────────────────────────────


def test_idempotent_replay_returns_same_response_without_second_write(client, make_user, db):
    """The same key and the same body, twice: the second answers what the first did — the status, the JSON, byte for
    byte — with `Idempotent-Replayed: true` and its own request id; one transaction, one audit row, and the key row
    holds the first answer."""
    email, jwt = make_user()
    writer = agent(db, email)

    first = client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload())
    second = client.post(f"{TXNS}/", headers={**with_key(writer.headers), "X-Request-ID": "agent-run-0002"}, json=_payload())

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert second.content == first.content
    assert second.json() == first.json()
    assert REPLAYED not in first.headers
    assert second.headers[REPLAYED] == "true"
    assert second.headers["X-Request-ID"] == "agent-run-0002"
    assert len(list_transactions(client, jwt)) == 1
    assert actions(db, writer.token.id) == ["transaction.create"]
    row, = keys(db, writer.token.id)
    assert (row.key, row.response_status, row.response_body) == (KEY, 201, first.json())


def test_a_204_is_stored_and_replayed_as_a_204_with_the_header(client, make_user, db):
    """A delete: the status is stored, no body. The replay is a 204 with the header — not the 404 the row's absence
    would answer were the delete attempted again."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    txn = client.post(f"{TXNS}/", headers=auth(jwt), json=_payload()).json()

    first = client.delete(f"{TXNS}/{txn['id']}", headers=with_key(writer.headers))
    second = client.delete(f"{TXNS}/{txn['id']}", headers=with_key(writer.headers))

    assert (first.status_code, second.status_code) == (204, 204), second.text
    assert first.content == second.content == b""
    assert REPLAYED not in first.headers and second.headers[REPLAYED] == "true"
    assert list_transactions(client, jwt) == []
    assert actions(db, writer.token.id) == ["transaction.delete"]
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (204, None)


def test_a_write_that_fails_inside_its_transaction_leaves_no_key_row_and_the_key_can_be_retried(client, make_user, db, monkeypatch):
    """The key row is claimed and written inside the write's transaction: a write that fails after that — here after
    its change was flushed — rolls back with its key row. Nothing stays, and the retry runs as the first time."""
    email, jwt = make_user()
    writer = agent(db, email)
    real = transaction_service.create_manual

    def gone_after_flush(session, data, user_id):
        real(session, data, user_id)  # written and flushed, like a service would
        raise RuntimeError("connection lost before the commit")

    monkeypatch.setattr(transaction_service, "create_manual", gone_after_flush)
    failed = client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload())

    assert failed.status_code == 500, failed.text
    assert failed.json()["code"] == "internal_error"
    assert REPLAYED not in failed.headers
    assert keys(db) == []
    assert list_transactions(client, jwt) == [] and actions(db, writer.token.id) == []
    monkeypatch.setattr(transaction_service, "create_manual", real)

    retried = client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload())

    assert retried.status_code == 201, retried.text
    assert REPLAYED not in retried.headers
    assert [t["description"] for t in list_transactions(client, jwt)] == ["Coffee"]
    assert actions(db, writer.token.id) == ["transaction.create"]
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (201, retried.json())


def test_a_write_refused_inside_its_transaction_by_a_limit_leaves_no_key_row_and_the_key_can_be_retried(client, make_user, db):
    """The limits are judged inside the transaction, after the key was claimed: a refusal rolls the key row back with
    everything else, under the same key as under another one. Once the limit allows, the same key goes through."""
    email, _ = make_user()
    writer = agent(db, email, limits={"daily_writes": 1})  # allow_delete stays false
    first = client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload())
    assert first.status_code == 201, first.text  # the one write of the day

    refused = [
        (client.delete(f"{TXNS}/{first.json()['id']}", headers=with_key(writer.headers, f"{KEY}-c")), "allow_delete"),
        (client.post(f"{TXNS}/", headers=with_key(writer.headers, f"{KEY}-b"), json=_payload(date="2026-01-06")), "daily_writes"),
    ]

    assert [(response.status_code, response.json()["code"], response.json()["detail"]) for response, _ in refused] == [
        (422, "limit_exceeded", "Limit 'allow_delete'."),
        (422, "limit_exceeded", "Limit 'daily_writes'."),
    ]
    assert all(REPLAYED not in response.headers for response, _ in refused)
    assert [row.key for row in keys(db, writer.token.id)] == [KEY]
    assert actions(db, writer.token.id) == ["transaction.create"]

    writer.token.limits = None
    db.commit()

    retried = client.post(f"{TXNS}/", headers=with_key(writer.headers, f"{KEY}-b"), json=_payload(date="2026-01-06"))

    assert retried.status_code == 201, retried.text
    assert REPLAYED not in retried.headers
    assert [row.key for row in keys(db, writer.token.id)] == [KEY, f"{KEY}-b"]


@pytest.mark.parametrize(
    ("method", "path", "detail"),
    [
        pytest.param("PATCH", f"{TXNS}/999999", "Transaction not found.", id="update-transaction"),
        pytest.param("DELETE", f"{TXNS}/999999", "Transaction not found.", id="delete-transaction"),
        pytest.param("PATCH", f"{CATS}/999999", "Category not found.", id="update-category"),
        pytest.param("DELETE", f"{API}/rules/999999", "Rule not found.", id="delete-rule"),
    ],
)
def test_a_404_answered_after_the_transaction_committed_releases_the_key(client, make_user, db, method, path, detail):
    """The decision for a 4xx that comes out after the transaction committed — four routes answer their 404 that way:
    they look the row up inside the transaction, find nothing, commit the key row alone and raise after the block.
    Nothing was written, so the key row is released and the same key can be used again: a retry answers the same 404
    or, should the row exist by then, does the write once. Stored, the key would replay a 404 for ever; left as it is,
    it would answer 409 for 24 hours and then be taken over — both lock a key away for a request that did nothing."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})

    response = client.request(method, path, headers={**with_key(writer.headers), **JSON}, content=b'{"description": "Tea"}')

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": detail}
    assert REPLAYED not in response.headers
    assert keys(db) == []
    assert actions(db, writer.token.id) == []

    with_key_afterwards = client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload())

    assert with_key_afterwards.status_code == 201, with_key_afterwards.text
    assert REPLAYED not in with_key_afterwards.headers
    assert len(list_transactions(client, jwt)) == 1
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (201, with_key_afterwards.json())


def test_a_refused_take_over_leaves_the_stranded_row_to_the_24_hour_rule(client, make_user, db, clock):
    """A take-over that is then refused rolls back whole: the stranded row is as it was — the old hash, the old
    timestamp, no answer — and is not the refused request's to release, whatever answered the refusal: the error
    middleware outside (an ApiError, here the limit), or the framework inside (an HTTPException raised in the
    transaction, here the 404 of nothing to categorize, whose response passes the idempotency middleware). Releasing
    a rolled-back take-over would also race a second one: its UPDATE would find no row and end as a 500."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 0})
    food = create_category(client, jwt, "Food")
    stranded = response_less_row(
        db, writer, path=f"{TXNS}/", body=_body(description="Old"), created_at=clock() - timedelta(hours=25)
    )

    by_limit = client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload(description="New"))
    nothing_to_categorize = client.post(f"{TXNS}/999999/categorize", headers=with_key(writer.headers), json={"category_id": food["id"]})

    assert (by_limit.status_code, nothing_to_categorize.status_code) == (422, 404), by_limit.text + nothing_to_categorize.text
    assert by_limit.json() == {"detail": "Limit 'daily_writes'.", "code": "limit_exceeded", "request_id": REQUEST_ID}
    assert nothing_to_categorize.json() == {"detail": "Transaction not found."}
    assert REPLAYED not in nothing_to_categorize.headers
    assert list_transactions(client, jwt) == [] and actions(db, writer.token.id) == []
    row, = keys(db, writer.token.id)
    assert row.id == stranded.id
    assert row.request_hash == hash_of("POST", f"{TXNS}/", _body(description="Old"))
    assert row.created_at == clock() - timedelta(hours=25)
    assert (row.response_status, row.response_body) == (None, None)


def test_a_write_refused_before_its_transaction_leaves_no_key_row(client, make_user, db, monkeypatch):
    """What the framework or a route refuses before the write's transaction — validation, a missing category, a name
    that exists, a missing scope, the rate limit — never reaches the key: no row, and the key works afterwards."""
    email, _ = make_user()
    writer = agent(db, email)
    reader = agent(db, email, scopes=["read"])
    refusals = [
        (client.post(f"{TXNS}/", headers=with_key(writer.headers), json={"date": "2026-01-05"}), 422),  # validation
        (client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload(category_id=999999)), 404),  # no such category
        (client.post(f"{CATS}/", headers=with_key(writer.headers), json={"name": "Other"}), 409),  # the name exists: a route's own check
        (client.post(f"{TXNS}/", headers=with_key(reader.headers), json=_payload()), 403),  # the read scope only
    ]
    monkeypatch.setattr("app.api.deps.rate_limiter", RateLimiter(limit=lambda: 0))
    refusals.append((client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload()), 429))
    for response, status in refusals:
        assert response.status_code == status, response.text
        assert keys(db) == []

    monkeypatch.setattr("app.api.deps.rate_limiter", RateLimiter(limit=lambda: 120))

    assert client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload()).status_code == 201
    assert len(keys(db)) == 1


def test_a_failure_to_store_the_answer_is_logged_and_the_answer_still_goes_out(client, make_user, db, monkeypatch, caplog):
    """Storing runs after the answer was sent, in its own session: a failure there is logged with the request id and never
    turned into an error for the client, whose answer is out already. The row stays without its answer, so the key answers
    409 until the row is 24 hours old: a retry must not write twice."""
    email, _ = make_user()
    writer = agent(db, email)

    def store_broken(self, session, claim, status_code, body):
        raise RuntimeError("database gone after the answer")

    monkeypatch.setattr(IdempotencyService, "store", store_broken)
    with caplog.at_level(logging.ERROR, logger="app.main"):
        response = client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload())

    assert response.status_code == 201, response.text
    assert REPLAYED not in response.headers
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (None, None)
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1, [record.getMessage() for record in errors]
    assert REQUEST_ID in errors[0].getMessage() and "Idempotency-Key" in errors[0].getMessage()
    assert client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload()).status_code == 409


def test_a_replay_is_rate_limited_as_any_request_is(client, make_user, db, monkeypatch):
    """A replay is a request like any other: the rate limit is judged in front of it (in `get_auth_context`, as is the
    token), so a replay over the limit answers 429 and the stored answer waits for the next one."""
    email, _ = make_user()
    writer = agent(db, email)
    body = _body()
    stored = stored_response(db, writer, path=f"{TXNS}/", body=body, status=201, response={"id": 41})
    monkeypatch.setattr("app.api.deps.rate_limiter", RateLimiter(limit=lambda: 0))

    response = post_body(client, f"{TXNS}/", body, with_key(writer.headers))

    assert response.status_code == 429, response.text
    assert response.json() == {"detail": "Rate limit exceeded.", "code": "rate_limited", "request_id": REQUEST_ID}
    assert "Retry-After" in response.headers
    assert REPLAYED not in response.headers
    assert [(row.id, row.response_status, row.response_body) for row in keys(db)] == [(stored.id, 201, {"id": 41})]


def test_a_create_whose_name_check_precedes_the_transaction_answers_409_on_a_retry_not_the_stored_201(client, make_user, db):
    """Known gap, pinned so that a change is a decision: three create routes look the name up in front of their
    transaction (categories, budgets, presets), so a retry with the key meets that lookup first and gets its 409 —
    true, since the first run created the row, but not the stored 201 with `Idempotent-Replayed: true`. The claim
    cannot move in front of it from inside `agent_transaction`; the lookup belongs under the lock, after the claim.
    Every other write decides inside the transaction and replays."""
    email, jwt = make_user()
    writer = agent(db, email)

    first = client.post(f"{CATS}/", headers=with_key(writer.headers), json={"name": "Spare"})
    second = client.post(f"{CATS}/", headers=with_key(writer.headers), json={"name": "Spare"})

    assert (first.status_code, second.status_code) == (201, 409), second.text
    assert second.json() == {"detail": "Category 'Spare' already exists."}
    assert REPLAYED not in second.headers
    assert "Spare" in _names(client, jwt, "categories")
    assert actions(db, writer.token.id) == ["category.create"]
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (201, first.json())  # stored, just not reached by the retry


# ── In progress ──────────────────────────────────────────────────────────────


def test_a_second_request_with_the_key_of_a_write_in_progress_answers_409(client, make_user, db, monkeypatch):
    """Request A is held inside its transaction, after its count; B arrives with the same key and waits for the token's
    row lock. A commits and its answer goes out, but its storing is held back here; B takes the lock and finds the key
    row without its answer: 409 `idempotency_in_progress`, nothing written. (Had A's storing run meanwhile, B would
    have found the answer and replayed it — the other legitimate outcome of this race.)"""
    email, jwt = make_user()
    writer = agent(db, email)
    storing = threading.Event()
    release_store = threading.Event()
    real_store = IdempotencyService.store

    def store_held(self, session, claim, status_code, body):
        storing.set()
        assert release_store.wait(TIMEOUT), "request A's answer was never stored"
        real_store(self, session, claim, status_code, body)

    monkeypatch.setattr(IdempotencyService, "store", store_held)
    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload()))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        b_thread, b = request_in_thread(lambda: client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload()))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached the token's row lock"
            # With the lock B is blocked in the database and cannot answer before A commits: let A go without waiting for B.
            rendezvous.release_a.set()
        finally:
            rendezvous.release_a.set()
        assert storing.wait(TIMEOUT), "request A never came to store its answer"
        b_thread.join(TIMEOUT)
        release_store.set()
        a_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

    assert a["response"].status_code == 201, a["response"].text
    refused = b["response"]
    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": IN_PROGRESS_DETAIL, "code": "idempotency_in_progress", "request_id": REQUEST_ID}
    assert REPLAYED not in refused.headers
    assert [t["description"] for t in list_transactions(client, jwt)] == ["Coffee"]
    assert actions(db, writer.token.id) == ["transaction.create"]
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (201, a["response"].json())  # A's answer, once A was let go


def test_a_key_without_an_answer_answers_409_while_under_24_hours_old_and_is_taken_over_from_then(client, make_user, db, clock):
    """A request that committed its write but never stored its answer (a crash in between) leaves the row without one.
    Under 24 hours the key answers 409; from 24 hours on the row is taken over: hash replaced, timestamp reset, the
    request runs."""
    email, jwt = make_user()
    writer = agent(db, email)
    body = _body()
    stranded = response_less_row(
        db, writer, path=f"{TXNS}/", body=body, created_at=clock() - timedelta(hours=24, microseconds=-1)
    )

    refused = post_body(client, f"{TXNS}/", body, with_key(writer.headers))

    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": IN_PROGRESS_DETAIL, "code": "idempotency_in_progress", "request_id": REQUEST_ID}
    assert list_transactions(client, jwt) == []
    assert actions(db, writer.token.id) == []

    clock.advance(microseconds=1)  # the row is 24 hours old to the microsecond

    response = post_body(client, f"{TXNS}/", body, with_key(writer.headers))

    assert response.status_code == 201, response.text
    assert REPLAYED not in response.headers
    assert [t["description"] for t in list_transactions(client, jwt)] == ["Coffee"]
    assert actions(db, writer.token.id) == ["transaction.create"]
    row, = keys(db, writer.token.id)
    assert row.id == stranded.id
    assert row.request_hash == hash_of("POST", f"{TXNS}/", body) == stranded.request_hash  # the same request: the hash stays
    assert row.created_at == clock()  # the timestamp was reset
    assert (row.response_status, row.response_body) == (201, response.json())  # and this request's answer stored


def test_a_taken_over_row_holds_the_new_hash_and_the_old_request_is_a_conflict_from_then(client, make_user, db, clock):
    """After the take-over the row belongs to the new request: its hash and its timestamp. The request the key was
    first used for is another request now and answers 422 `idempotency_conflict`."""
    email, jwt = make_user()
    writer = agent(db, email)
    old = response_less_row(db, writer, path=f"{TXNS}/", body=_body(description="Old"), created_at=clock() - timedelta(hours=25))
    clock.advance(hours=24)

    response = post_body(client, f"{TXNS}/", _body(description="New"), with_key(writer.headers))

    assert response.status_code == 201, response.text
    row, = keys(db, writer.token.id)
    assert row.id == old.id
    assert row.request_hash == hash_of("POST", f"{TXNS}/", _body(description="New"))
    assert row.created_at == clock()
    assert [t["description"] for t in list_transactions(client, jwt)] == ["New"]

    again = post_body(client, f"{TXNS}/", _body(description="Old"), with_key(writer.headers))

    assert again.status_code == 422, again.text
    assert again.json()["code"] == "idempotency_conflict"


# ── Multipart uploads ───────────────────────────────────────────────────────


def _upload(
    client, writer, *, content: bytes = CSV, filename: str = "export.csv", key: str = KEY, form: dict | None = None, request_id: str = REQUEST_ID
):
    """An agent's CSV upload with the key, as a client sends it: a random boundary of its own every time."""
    return client.post(
        IMPORTS,
        headers=with_key({**writer.headers, "X-Request-ID": request_id}, key),
        files={"file": (filename, content, "text/csv")},
        data=form,
    )


def test_the_same_upload_twice_with_the_same_key_starts_one_import_and_replays_it(client, make_user, db):
    """Every request chooses its own multipart boundary, so the raw bodies of two identical uploads differ: the hash
    covers the parts, not the bytes. The second upload answers the first one's 202 with `Idempotent-Replayed: true`
    and its own request id; one import job, one import, one audit row, and the row holds the first answer."""
    email, jwt = make_user()
    writer = agent(db, email)

    first = _upload(client, writer)
    second = _upload(client, writer, request_id="agent-run-0002")

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert second.content == first.content
    assert REPLAYED not in first.headers and second.headers[REPLAYED] == "true"
    assert second.headers["X-Request-ID"] == "agent-run-0002"
    assert [job["id"] for job in client.get(f"{API}/imports/", headers=auth(jwt)).json()] == [first.json()["id"]]
    assert [t["description"] for t in list_transactions(client, jwt)] == ["Supermarkt"]
    assert actions(db, writer.token.id) == ["import.start"]
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (202, first.json())


def test_two_multipart_bodies_with_the_same_parts_and_another_boundary_are_the_same_request(client, make_user, db):
    """The boundary is read from the Content-Type and left out of the hash: two bodies with the same parts, each with
    its own boundary on the wire, are one request. The parts are hashed as the route reads them: the name, the file
    name and the content of each, form fields and the file alike."""
    email, _ = make_user()
    writer = agent(db, email)
    parts = (("file", "export.csv", CSV), ("delimiter", None, b","))
    type_a, body_a = multipart("----A", *parts)
    type_b, body_b = multipart("----B", *parts)
    assert body_a != body_b

    first = client.post(IMPORTS, headers={**with_key(writer.headers), "Content-Type": type_a}, content=body_a)
    second = client.post(IMPORTS, headers={**with_key(writer.headers), "Content-Type": type_b}, content=body_b)

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert second.content == first.content and second.headers[REPLAYED] == "true"
    assert len(keys(db, writer.token.id)) == 1


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"content": CSV.replace(b"-1.00", b"-2.00")}, id="another-file-content"),
        pytest.param({"filename": "other.csv"}, id="another-file-name"),
        pytest.param({"form": {"delimiter": ";"}}, id="another-form-field-value"),
        pytest.param({"form": {"delimiter": ",", "encoding": "latin-1"}}, id="another-form-field-added"),
    ],
)
def test_the_same_key_for_another_upload_answers_idempotency_conflict_and_imports_nothing(client, make_user, db, changes):
    """The key is bound to one upload: another file content, another file name, another value of a form field or
    another field is another request — 422 `idempotency_conflict`, no second job, no second import, no audit row,
    the row as it was."""
    email, jwt = make_user()
    writer = agent(db, email)
    same = {"content": CSV, "filename": "export.csv", "form": {"delimiter": ","}}
    first = _upload(client, writer, **same)
    assert first.status_code == 202, first.text
    row, = keys(db, writer.token.id)
    before = (row.id, row.request_hash, row.response_status, row.response_body, row.created_at)

    second = _upload(client, writer, **{**same, **changes})

    assert second.status_code == 422, second.text
    assert second.json() == {"detail": CONFLICT_DETAIL, "code": "idempotency_conflict", "request_id": REQUEST_ID}
    assert REPLAYED not in second.headers
    assert [job["id"] for job in client.get(f"{API}/imports/", headers=auth(jwt)).json()] == [first.json()["id"]]
    assert [t["description"] for t in list_transactions(client, jwt)] == ["Supermarkt"]
    assert actions(db, writer.token.id) == ["import.start"]
    after, = keys(db, writer.token.id)
    assert (after.id, after.request_hash, after.response_status, after.response_body, after.created_at) == before


def test_an_upload_refused_before_or_inside_its_transaction_leaves_no_key_row(client, make_user, db):
    """As for every write: a non-CSV name is refused by the route in front of its transaction, the daily limit inside
    it. Neither leaves a key row; once the limit allows, the key goes through."""
    email, _ = make_user()
    writer = agent(db, email, limits={"daily_writes": 1})

    not_csv = _upload(client, writer, filename="export.txt")
    first = _upload(client, writer)
    by_limit = _upload(client, writer, key=f"{KEY}-b", content=CSV.replace(b"-1.00", b"-2.00"))

    assert (not_csv.status_code, first.status_code, by_limit.status_code) == (400, 202, 422), not_csv.text + by_limit.text
    assert by_limit.json() == {"detail": "Limit 'daily_writes'.", "code": "limit_exceeded", "request_id": REQUEST_ID}
    assert [row.key for row in keys(db, writer.token.id)] == [KEY]
    assert actions(db, writer.token.id) == ["import.start"]

    writer.token.limits = None
    db.commit()

    retried = _upload(client, writer, key=f"{KEY}-b", content=CSV.replace(b"-1.00", b"-2.00"))

    assert retried.status_code == 202, retried.text
    assert [row.key for row in keys(db, writer.token.id)] == [KEY, f"{KEY}-b"]


def test_a_user_session_ignores_the_key_on_an_upload(client, make_user, db):
    """The multipart body of a user's upload passes the middleware the same way, key or not: two identical uploads
    with one key start two jobs (the import's own duplicate check is another matter), and no key row is written."""
    _, jwt = make_user()
    uploads = [
        client.post(IMPORTS, headers={**auth(jwt), HEADER: KEY}, files={"file": ("export.csv", CSV, "text/csv")})
        for _ in range(2)
    ]

    assert [response.status_code for response in uploads] == [202, 202]
    assert all(REPLAYED not in response.headers for response in uploads)
    assert [job["id"] for job in client.get(f"{API}/imports/", headers=auth(jwt)).json()] == sorted(
        (uploads[0].json()["id"], uploads[1].json()["id"]), reverse=True
    )
    assert len({uploads[0].json()["id"], uploads[1].json()["id"]}) == 2
    assert keys(db) == []


def test_the_multipart_hash_covers_the_parts_not_the_boundary():
    """What `request_hash` gets for a multipart body: the parts in their order, each with name, file name and content.
    Same parts and another boundary: the same. Another content, file name, field or order: another. Anything that is
    not a parsable multipart/form-data body is hashed as it is."""
    from app.services.idempotency_service import hashed_body, request_hash

    def of(content_type: str, body: bytes) -> str:
        return request_hash("POST", IMPORTS, b"", hashed_body(content_type, body))

    type_a, body_a = multipart("----A", ("file", "export.csv", CSV), ("delimiter", None, b","))
    type_b, body_b = multipart("----B", ("file", "export.csv", CSV), ("delimiter", None, b","))
    assert body_a != body_b
    assert of(type_a, body_a) == of(type_b, body_b)
    assert of(type_a, body_a) != of(*multipart("----A", ("file", "export.csv", CSV.replace(b"1.00", b"2.00")), ("delimiter", None, b",")))
    assert of(type_a, body_a) != of(*multipart("----A", ("file", "other.csv", CSV), ("delimiter", None, b",")))
    assert of(type_a, body_a) != of(*multipart("----A", ("file", "export.csv", CSV), ("delimiter", None, b";")))
    assert of(type_a, body_a) != of(*multipart("----A", ("delimiter", None, b","), ("file", "export.csv", CSV)))  # another order
    assert hashed_body("application/json", b'{"a": 1}') == b'{"a": 1}'
    assert hashed_body(type_a, b"not a multipart body") == b"not a multipart body"
    assert hashed_body("multipart/form-data", b"--A\r\n") == b"--A\r\n"  # no boundary declared
    assert hashed_body(None, b"") == b""


# ── The key's value ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("", id="empty"),
        pytest.param("k" * 129, id="129-characters"),
        pytest.param("run 0001", id="space"),
        pytest.param("run\t0001", id="tab"),
        # Sent as the bytes a client would put on the wire: latin-1, which is how the server reads header values.
        pytest.param("caf\u00e9".encode("latin-1"), id="non-ascii"),
        pytest.param(b"\x7f", id="del"),
        pytest.param("~" + "k" * 127 + "!", id="129-characters-of-the-range"),
    ],
)
def test_an_invalid_key_answers_422_and_writes_nothing(client, make_user, db, key):
    email, jwt = make_user()
    writer = agent(db, email)

    response = client.post(f"{TXNS}/", headers={**writer.headers, HEADER: key}, json=_payload())

    assert response.status_code == 422, response.text
    assert response.json() == {"detail": INVALID_KEY_DETAIL, "code": "invalid_idempotency_key", "request_id": REQUEST_ID}
    assert list_transactions(client, jwt) == []
    assert actions(db, writer.token.id) == []
    assert keys(db) == []


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("k", id="one-character"),
        pytest.param("k" * 128, id="128-characters"),
        pytest.param("!", id="first-of-the-range"),
        pytest.param("~", id="last-of-the-range"),
        pytest.param(PRINTABLE_ASCII, id="every-printable-character"),
    ],
)
def test_keys_of_1_to_128_printable_ascii_characters_are_accepted(client, make_user, db, key):
    email, jwt = make_user()
    writer = agent(db, email)

    response = client.post(f"{TXNS}/", headers={**writer.headers, HEADER: key}, json=_payload())

    assert response.status_code == 201, response.text
    assert len(list_transactions(client, jwt)) == 1
    assert [row.key for row in keys(db, writer.token.id)] == [key]
    assert keys(db)[-1].request_hash == hash_of("POST", f"{TXNS}/", response.request.content)


# ── Not an agent's write ─────────────────────────────────────────────────────


def test_a_user_session_ignores_the_key(client, make_user, db):
    """Two identical POSTs of a user with the same key create two rows; the key is not even judged."""
    _, jwt = make_user()

    first = client.post(f"{TXNS}/", headers={**auth(jwt), HEADER: KEY}, json=_payload())
    second = client.post(f"{TXNS}/", headers={**auth(jwt), HEADER: KEY}, json=_payload())
    invalid = client.post(f"{TXNS}/", headers={**auth(jwt), HEADER: "not a valid key"}, json=_payload())

    assert (first.status_code, second.status_code, invalid.status_code) == (201, 201, 201)
    # The listing is newest first; the three entries are three distinct rows.
    assert sorted(t["id"] for t in list_transactions(client, jwt)) == sorted(
        [first.json()["id"], second.json()["id"], invalid.json()["id"]]
    )
    assert len({first.json()["id"], second.json()["id"], invalid.json()["id"]}) == 3
    assert keys(db) == []


def test_a_read_ignores_the_key(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email)

    response = client.get(f"{TXNS}/", headers={**writer.headers, HEADER: "not a valid key"})

    assert response.status_code == 200, response.text
    assert keys(db) == []


def test_a_write_without_the_key_leaves_no_row(client, make_user, db):
    email, _ = make_user()
    writer = agent(db, email)

    assert client.post(f"{TXNS}/", headers=writer.headers, json=_payload()).status_code == 201

    assert keys(db) == []


# ── The token's checks come first ────────────────────────────────────────────


def test_a_replay_of_a_paused_token_is_refused_as_any_request_is(client, make_user, db):
    email, jwt = make_user()
    writer = agent(db, email)
    body = _body()
    stored_response(db, writer, path=f"{TXNS}/", body=body, status=201, response={"id": 41})
    assert client.post(f"{API}/tokens/{writer.token.id}/pause", headers=auth(jwt)).status_code == 200

    response = post_body(client, f"{TXNS}/", body, with_key(writer.headers))

    assert response.status_code == 401, response.text
    assert response.json() == {"detail": "Token is paused."}
    assert REPLAYED not in response.headers


# ── The harness ──────────────────────────────────────────────────────────────


def test_the_harness_empties_idempotency_keys_before_every_test(client, make_user, db):
    """The accepted-key tests above left a key row each: conftest truncates idempotency_keys with the other tables,
    so this test starts with none."""
    assert keys(db) == []
