"""The Idempotency-Key of an agent's write: the key's value, the row its transaction claims, and the answer a retry gets
(idempotency_service, agent_writes.agent_transaction, the middleware in app.main)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from agent_helpers import REQUEST_ID, actions, agent
from helpers import API, auth, list_transactions
from idem_helpers import HEADER, JSON, KEY, clock, hash_of, keys, post_body, response_less_row, stored_response, with_key
from lock_helpers import TIMEOUT, a_held_after_its_count, request_in_thread

TXNS = f"{API}/transactions"
CATS = f"{API}/categories"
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


# ── In progress ──────────────────────────────────────────────────────────────


def test_a_second_request_with_the_key_of_a_write_in_progress_answers_409(client, make_user, db):
    """Request A is held inside its transaction, after its count; B arrives with the same key and waits for the token's
    row lock. A commits, B takes the lock and finds the key row without its answer: 409 `idempotency_in_progress`."""
    email, jwt = make_user()
    writer = agent(db, email)
    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload()))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        b_thread, b = request_in_thread(lambda: client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload()))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached the token's row lock"
        finally:
            rendezvous.release_a.set()
        a_thread.join(TIMEOUT)
        b_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

    assert a["response"].status_code == 201, a["response"].text
    refused = b["response"]
    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": IN_PROGRESS_DETAIL, "code": "idempotency_in_progress", "request_id": REQUEST_ID}
    assert REPLAYED not in refused.headers
    assert [t["description"] for t in list_transactions(client, jwt)] == ["Coffee"]
    assert actions(db, writer.token.id) == ["transaction.create"]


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
    assert row.response_status is None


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
