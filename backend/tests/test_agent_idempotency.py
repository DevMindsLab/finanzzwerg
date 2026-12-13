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

from app.api.v1 import imports
from app.services.idempotency_service import IdempotencyClaim, IdempotencyService, idempotency_service
from app.services.rate_limit_service import RateLimiter
from app.services.transaction_service import transaction_service

TXNS = f"{API}/transactions"
CATS = f"{API}/categories"
BUDGETS = f"{API}/budgets"
PRESETS = f"{API}/presets"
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


# The three create routes that look a name up in front of their write — categories, budgets (a budget per category),
# presets: the route, the agent's payload on each (`food`: a category of the user), what the route answers once that
# name is taken, and the user's listing that shows what was created.
CREATES = {
    "category": {"path": f"{CATS}/", "payload": lambda food: {"name": "Spare"}, "taken": "Category 'Spare' already exists.", "listing": "categories"},
    "budget": {
        "path": f"{BUDGETS}/",
        "payload": lambda food: {"category_id": food["id"], "amount": "200.00"},
        "taken": "A budget for this category already exists.",
        "listing": "budgets",
    },
    "preset": {
        "path": f"{PRESETS}/",
        "payload": lambda food: {"name": "bank", "profile": {"delimiter": ";"}},
        "taken": "A preset named 'bank' already exists.",
        "listing": "presets",
    },
}
ROUTES = ["category", "budget", "preset"]


def _create(client, route: str, food: dict, headers: dict):
    """A create on one of the three routes, as an agent or a user sends it (the headers decide)."""
    return client.post(CREATES[route]["path"], headers=headers, json=CREATES[route]["payload"](food))


def _created(client, jwt: str, route: str) -> list:
    """What the three creates left behind, as the user's listing shows it: the names, the budgeted categories, the names."""
    listing = client.get(f"{API}/{CREATES[route]['listing']}/", headers=auth(jwt)).json()
    if route == "budget":
        return [budget["category_id"] for budget in listing]
    return [row["name"] for row in listing if row["name"] in ("Spare", "bank")]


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
    """What the framework or a route refuses before the write's transaction — validation, a missing category, a missing
    scope, the rate limit — never reaches the key: no row, and the key works afterwards. The 409 of a name that exists
    (a default category, here) is raised inside the transaction for an agent since the create routes look the name up
    after the claim: it rolls the key row back with everything else — no row either way."""
    email, _ = make_user()
    writer = agent(db, email)
    reader = agent(db, email, scopes=["read"])
    refusals = [
        (client.post(f"{TXNS}/", headers=with_key(writer.headers), json={"date": "2026-01-05"}), 422),  # validation
        (client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload(category_id=999999)), 404),  # no such category
        (client.post(f"{CATS}/", headers=with_key(writer.headers), json={"name": "Other"}), 409),  # the name exists: a route's own check, rolled back with the key row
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


def test_an_answer_that_is_not_json_is_left_unstored_with_a_warning_that_names_the_reason(client, make_user, db, caplog):
    """Only JSON can be stored under a key, since the replay answers it as JSON: a 2xx whose body is not one — no route
    of this API answers that, but the middleware stores whatever went out — is left as it is by store(). A warning names
    the reason and nothing is raised (before: the decoder's exception, which the middleware logged as an error); the row
    stays without its answer, so the key answers 409 until the 24 hour take-over repeats the write."""
    email, _ = make_user()
    writer = agent(db, email)
    row = response_less_row(db, writer, path=f"{TXNS}/", body=_body(), created_at=datetime.now(timezone.utc))
    claim = IdempotencyClaim(key=KEY, request_hash=row.request_hash, row_id=row.id)

    with caplog.at_level(logging.WARNING, logger="app.services.idempotency_service"):
        idempotency_service.store(db, claim, 200, b"<html>not JSON</html>")

    after, = keys(db)
    assert (after.id, after.response_status, after.response_body) == (row.id, None, None)
    warnings = [record for record in caplog.records if record.name == "app.services.idempotency_service"]
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    message = warnings[0].getMessage()
    assert warnings[0].levelno == logging.WARNING and "not JSON" in message and KEY in message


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


@pytest.mark.parametrize("route", ROUTES)
def test_a_replayed_create_answers_the_stored_201_with_the_header_on_every_create_route(client, make_user, db, route):
    """Categories, budgets and presets look the name up inside their transaction, after the key was claimed — like every
    other refusal of an agent's write —, so a retry with the key of a successful create reaches the key's decision: it
    answers the first 201 byte for byte, with `Idempotent-Replayed: true` and its own request id, not the 409 of the
    name the first run created. One row, one audit row; the key row holds the first answer."""
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")

    first = _create(client, route, food, with_key(writer.headers))
    second = _create(client, route, food, {**with_key(writer.headers), "X-Request-ID": "agent-run-0002"})

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert second.content == first.content
    assert REPLAYED not in first.headers and second.headers[REPLAYED] == "true"
    assert second.headers["X-Request-ID"] == "agent-run-0002"
    made = first.json()
    assert _created(client, jwt, route) == [made["category_id"] if route == "budget" else made["name"]]
    assert actions(db, writer.token.id) == [f"{route}.create"]
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (201, first.json())


@pytest.mark.parametrize("route", ROUTES)
def test_a_create_refused_by_a_taken_name_answers_409_before_the_limit_and_leaves_no_key_row(client, make_user, db, route):
    """The user has the name already; the agent's create under a key answers the route's 409. It is raised inside the
    transaction now, after the claim, and rolls the claimed key row back with everything else: no key row, no audit row,
    and the key is free afterwards. The lookup comes before the limits, as before: 409, not the exhausted daily limit."""
    email, jwt = make_user()
    writer = agent(db, email, limits={"daily_writes": 0})
    food = create_category(client, jwt, "Food")
    assert _create(client, route, food, auth(jwt)).status_code == 201  # the name is the user's now

    refused = _create(client, route, food, with_key(writer.headers))

    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": CREATES[route]["taken"]}
    assert REPLAYED not in refused.headers
    assert keys(db) == []
    assert actions(db, writer.token.id) == []

    writer.token.limits = None
    db.commit()
    accepted = client.post(f"{TXNS}/", headers=with_key(writer.headers), json=_payload())

    assert accepted.status_code == 201, accepted.text
    assert REPLAYED not in accepted.headers
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (201, accepted.json())


@pytest.mark.parametrize("route", ROUTES)
def test_the_name_is_looked_up_under_the_lock_after_the_claim(client, make_user, db, route):
    """Request A's create is held inside its transaction, after its count; B — the same token, the same name, another
    key — arrives and waits for the token's row lock. A commits; B takes the lock and looks the name up there, under the
    lock: it finds A's row and answers 409, rolling its own key row back. (With the lookup in front of the transaction B
    saw no such name, waited for A, and then broke on the database's unique constraint: a 500.)"""
    email, jwt = make_user()
    writer = agent(db, email)
    food = create_category(client, jwt, "Food")

    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: _create(client, route, food, with_key(writer.headers)))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        b_thread, b = request_in_thread(lambda: _create(client, route, food, with_key(writer.headers, f"{KEY}-b")))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached the token's row lock"
        finally:
            rendezvous.release_a.set()
        b_thread.join(TIMEOUT)
        a_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

    assert a["response"].status_code == 201, a["response"].text
    refused = b["response"]
    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": CREATES[route]["taken"]}
    assert REPLAYED not in refused.headers
    made = a["response"].json()
    assert _created(client, jwt, route) == [made["category_id"] if route == "budget" else made["name"]]
    assert actions(db, writer.token.id) == [f"{route}.create"]
    assert [row.key for row in keys(db, writer.token.id)] == [KEY]  # B's key row went back with its 409


@pytest.mark.parametrize("route", ROUTES)
def test_a_user_session_s_create_answers_the_same_409_and_404_and_ignores_the_key(client, make_user, db, route):
    """The user's path is unchanged: the name is looked up in front of the transaction, a taken one answers 409, and the
    key is ignored entirely — no key row, and the same key on the second create is the same 409."""
    _, jwt = make_user()
    food = create_category(client, jwt, "Food")

    first = _create(client, route, food, {**auth(jwt), HEADER: KEY})
    second = _create(client, route, food, {**auth(jwt), HEADER: KEY})
    no_category = client.post(f"{BUDGETS}/", headers={**auth(jwt), HEADER: KEY}, json={"category_id": 999999, "amount": "200.00"})

    assert (first.status_code, second.status_code) == (201, 409), second.text
    assert second.json() == {"detail": CREATES[route]["taken"]}
    assert REPLAYED not in second.headers
    assert no_category.status_code == 404 and no_category.json() == {"detail": "Category not found."}
    assert keys(db) == []


# ── A rename decides under the claim too (update_category) ──

TAKEN = "Category 'Büdchen' already exists."


def _rename(client, headers: dict, category: dict, name: str = "Büdchen"):
    return client.patch(f"{CATS}/{category['id']}", headers=headers, json={"name": name})


def test_a_replayed_rename_answers_the_stored_200_even_when_the_name_is_another_category_s_now(client, make_user, db):
    """The rename of a category looks the name up inside its transaction, after the key was claimed — like the
    creates: a retry with the key of a successful rename reaches the key's decision and answers the first 200 byte for
    byte, with `Idempotent-Replayed: true` and its own request id. Also when another category carries that name by
    now (the user renamed the first one away and made a new one with the name): the lookup in front of the
    transaction met that category first and answered its 409. One audit row; nothing changes."""
    email, jwt = make_user()
    writer = agent(db, email)
    kiosk = create_category(client, jwt, "Kiosk")

    first = _rename(client, with_key(writer.headers), kiosk)
    assert first.status_code == 200, first.text
    assert client.patch(f"{CATS}/{kiosk['id']}", headers=auth(jwt), json={"name": "Späti"}).status_code == 200
    create_category(client, jwt, "Büdchen")  # the name is another category's now

    second = _rename(client, {**with_key(writer.headers), "X-Request-ID": "agent-run-0002"}, kiosk)

    assert second.status_code == 200, second.text
    assert second.content == first.content
    assert REPLAYED not in first.headers and second.headers[REPLAYED] == "true"
    assert second.headers["X-Request-ID"] == "agent-run-0002"
    names = [row["name"] for row in client.get(f"{CATS}/", headers=auth(jwt)).json() if row["name"] in ("Kiosk", "Späti", "Büdchen")]
    assert names.count("Büdchen") == 1 and names.count("Späti") == 1, names  # the user's new one; the renamed one, not back
    assert actions(db, writer.token.id) == ["category.update"]
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (200, first.json())


def test_the_rename_s_name_is_looked_up_under_the_lock_after_the_claim(client, make_user, db):
    """Request A's rename to a name is held inside its transaction, after its count; B — the same token, another
    category, the same name, another key — arrives and waits for the token's row lock. A commits; B takes the lock and
    looks the name up there, under the lock: it finds A's row and answers 409, rolling its own key row back. (With the
    lookup in front of the transaction B saw no such name, waited for A, and then broke on the database's unique
    constraint: a 500.) One 200, one 409; one audit row."""
    email, jwt = make_user()
    writer = agent(db, email)
    kiosk = create_category(client, jwt, "Kiosk")
    spaeti = create_category(client, jwt, "Späti")

    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: _rename(client, with_key(writer.headers), kiosk))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        b_thread, b = request_in_thread(lambda: _rename(client, with_key(writer.headers, f"{KEY}-b"), spaeti))
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached the token's row lock"
        finally:
            rendezvous.release_a.set()
        b_thread.join(TIMEOUT)
        a_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

    assert a["response"].status_code == 200, a["response"].text
    refused = b["response"]
    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": TAKEN}
    assert REPLAYED not in refused.headers
    names = sorted(row["name"] for row in client.get(f"{CATS}/", headers=auth(jwt)).json() if row["name"] in ("Kiosk", "Späti", "Büdchen"))
    assert names == ["Büdchen", "Späti"], names
    assert actions(db, writer.token.id) == ["category.update"]
    assert [row.key for row in keys(db, writer.token.id)] == [KEY]  # B's key row went back with its 409


def test_a_user_session_s_rename_answers_the_same_409_and_404_and_ignores_the_key(client, make_user, db):
    """The user's path is unchanged: the name is looked up in front of the transaction, another category's name
    answers 409, the category's own name is accepted (nothing of it is another's), a missing category 404, and the
    key is ignored entirely."""
    _, jwt = make_user()
    kiosk = create_category(client, jwt, "Kiosk")
    create_category(client, jwt, "Späti")
    headers = {**auth(jwt), HEADER: KEY}

    refused = client.patch(f"{CATS}/{kiosk['id']}", headers=headers, json={"name": "Späti"})
    again = client.patch(f"{CATS}/{kiosk['id']}", headers=headers, json={"name": "Späti"})
    own = client.patch(f"{CATS}/{kiosk['id']}", headers=headers, json={"name": "Kiosk"})
    missing = client.patch(f"{CATS}/999999", headers=headers, json={"name": "Elsewhere"})

    assert (refused.status_code, again.status_code) == (409, 409), again.text
    assert refused.json() == {"detail": "Category 'Späti' already exists."}
    assert REPLAYED not in again.headers
    assert own.status_code == 200, own.text
    assert missing.status_code == 404 and missing.json() == {"detail": "Category not found."}
    assert keys(db) == []


@pytest.mark.parametrize("which", ["missing", "another-user-s"])
def test_an_agent_s_budget_for_a_category_it_may_not_use_answers_404_and_leaves_no_key_row(client, make_user, db, which):
    """The ownership check of a budget's category moved inside the transaction for an agent too (it stays in front of it
    for a user): a category that does not exist, or another user's, answers 404 — before the limits — and rolls the key
    row back, so the key is free afterwards."""
    email, jwt = make_user()
    _, other = make_user()
    foreign = create_category(client, other, "Food")
    writer = agent(db, email, limits={"daily_writes": 0})

    refused = client.post(
        f"{BUDGETS}/", headers=with_key(writer.headers), json={"category_id": 999999 if which == "missing" else foreign["id"], "amount": "200.00"}
    )

    assert refused.status_code == 404, refused.text
    assert refused.json() == {"detail": "Category not found."}
    assert REPLAYED not in refused.headers
    assert keys(db) == [] and actions(db, writer.token.id) == []

    writer.token.limits = None
    db.commit()
    food = create_category(client, jwt, "Food")
    accepted = client.post(f"{BUDGETS}/", headers=with_key(writer.headers), json={"category_id": food["id"], "amount": "200.00"})

    assert accepted.status_code == 201, accepted.text
    assert REPLAYED not in accepted.headers
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (201, accepted.json())


def test_the_ownership_of_a_budget_s_category_is_judged_under_the_lock(client, make_user, db):
    """Request A — the agent's delete of a category — is held inside its transaction, after its count; B, the same token,
    creates a budget for that category under a key and waits for the lock. A commits: the category is gone. B takes the
    lock and judges the ownership there: 404, nothing written, no key row. (Judged in front of the transaction, B saw
    the category, waited for A, and then wrote a budget for a deleted one: a 500 on the foreign key.)"""
    email, jwt = make_user()
    writer = agent(db, email, limits={"allow_delete": True})
    food = create_category(client, jwt, "Food")

    with a_held_after_its_count() as rendezvous:
        a_thread, a = request_in_thread(lambda: client.delete(f"{CATS}/{food['id']}", headers=writer.headers))
        assert rendezvous.a_counted.wait(TIMEOUT), "request A never reached its count"
        b_thread, b = request_in_thread(
            lambda: client.post(f"{BUDGETS}/", headers=with_key(writer.headers), json={"category_id": food["id"], "amount": "200.00"})
        )
        try:
            assert rendezvous.b_arrived.wait(TIMEOUT), "request B never reached the token's row lock"
        finally:
            rendezvous.release_a.set()
        b_thread.join(TIMEOUT)
        a_thread.join(TIMEOUT)
        assert not a_thread.is_alive() and not b_thread.is_alive(), "a request did not finish"

    assert a["response"].status_code == 204, a["response"].text
    refused = b["response"]
    assert refused.status_code == 404, refused.text
    assert refused.json() == {"detail": "Category not found."}
    assert REPLAYED not in refused.headers
    assert client.get(f"{BUDGETS}/", headers=auth(jwt)).json() == []
    assert actions(db, writer.token.id) == ["category.delete"]
    assert keys(db) == []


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


def test_the_answer_of_an_upload_is_stored_once_its_last_byte_was_sent_not_after_the_background_import(
    client, make_user, db, monkeypatch
):
    """The 202 is stored as soon as the last of its bytes went out — its transaction is committed by then —, not after
    the app call returned, which awaits the background import: the import is held here, and the row holds the answer
    already, so a retry with the key during the import replays the 202 instead of 409 `idempotency_in_progress`. Before:
    the storing waited for the import, and a long one kept the key answering 409."""
    email, jwt = make_user()
    writer = agent(db, email)
    importing = threading.Event()
    release_import = threading.Event()
    real_import = imports._run_import

    def slow_import(job_id, content):
        importing.set()
        assert release_import.wait(TIMEOUT), "the import was never released"
        real_import(job_id, content)

    monkeypatch.setattr(imports, "_run_import", slow_import)
    stores = []
    real_store = IdempotencyService.store

    def counting_store(self, session, claim, status_code, body):
        stores.append(claim.key)
        real_store(self, session, claim, status_code, body)

    monkeypatch.setattr(IdempotencyService, "store", counting_store)  # ended exactly once per request, the replay not at all
    first_thread, first = request_in_thread(lambda: _upload(client, writer))
    try:
        assert importing.wait(TIMEOUT), "the upload never reached its import"
        row, = keys(db, writer.token.id)
        stored_during_the_import = (row.response_status, row.response_body)
        second = _upload(client, writer, request_id="agent-run-0002")
    finally:
        release_import.set()
    first_thread.join(TIMEOUT)
    assert not first_thread.is_alive(), "the upload did not finish"

    response = first["response"]
    assert response.status_code == 202, response.text
    assert REPLAYED not in response.headers
    assert stored_during_the_import == (202, response.json())
    assert second.status_code == 202, second.text
    assert second.content == response.content
    assert second.headers[REPLAYED] == "true" and second.headers["X-Request-ID"] == "agent-run-0002"
    assert [job["id"] for job in client.get(f"{API}/imports/", headers=auth(jwt)).json()] == [response.json()["id"]]
    assert [t["description"] for t in list_transactions(client, jwt)] == ["Supermarkt"]  # the import ran once, once let go
    assert actions(db, writer.token.id) == ["import.start"]
    assert stores == [KEY]  # stored once, before the import; the replay stored nothing
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (202, response.json())


def test_a_crash_in_the_background_import_leaves_the_upload_s_answer_stored_and_the_key_replayable(client, make_user, db, monkeypatch):
    """The import runs after the answer was stored, so a crash in it strands nothing: the row holds the 202, and a retry
    with the key replays it — no second job, and not 409 for 24 hours as before, when the storing came after the import
    and never ran for one that died."""
    email, jwt = make_user()
    writer = agent(db, email)

    def crashed_import(job_id, content):
        raise RuntimeError("the worker died mid-import")

    monkeypatch.setattr(imports, "_run_import", crashed_import)
    first = _upload(client, writer)  # the 202 went out before the crash; the test client does not re-raise what came after it

    assert first.status_code == 202, first.text
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (202, first.json())

    second = _upload(client, writer, request_id="agent-run-0002")

    assert second.status_code == 202, second.text
    assert second.content == first.content and second.headers[REPLAYED] == "true"
    assert [job["id"] for job in client.get(f"{API}/imports/", headers=auth(jwt)).json()] == [first.json()["id"]]
    assert actions(db, writer.token.id) == ["import.start"]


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
