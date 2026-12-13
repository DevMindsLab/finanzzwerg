"""The CSV upload does its database work off the event loop: an agent's upload that waits for the token's row lock
freezes no other request — nor does the hash of a keyed upload's body, several megabytes of it."""
from __future__ import annotations

import csv
import io
import threading
import time

import pytest

from agent_helpers import agent
from helpers import API, auth
from idem_helpers import hash_of, keys, with_key
from lock_helpers import TIMEOUT, lock_held, request_in_thread, wait_for_lock_waiters

from app import main
from app.services.idempotency_service import hashed_body

# A holder (the lock, the hash) lets go by itself after this long, so a test ends on code that stalls the loop instead
# of hanging.
HOLD_SECONDS = 6.0
# What counts as answered promptly: a third of the hold. The stalled loop answers only once the holder let go.
PROMPT = HOLD_SECONDS / 3
# A body of several megabytes, as the review measured the hash on one: 5000 lines of a kilobyte that the profile skips
# (skip_rows) in front of a CSV of one row. The hash covers the whole file; the import stays short.
SKIPPED_LINES = 5000


@pytest.fixture
def db():
    from app.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _csv(rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(("date", "amount", "description"))
    writer.writerows(rows)
    return buf.getvalue().encode()


def _megabytes_then_a_row() -> bytes:
    return (b"x" * 1023 + b"\r\n") * SKIPPED_LINES + _csv([["2026-01-05", "-12.50", "Supermarkt"]])


def test_an_agent_upload_waiting_for_the_lock_does_not_stall_other_requests(client, make_user, db):
    """Another write of the same token holds the lock; the agent's upload waits for it in the database. An unrelated
    request — /health, no auth, no database — is answered while the holder still holds. Before: the upload's lock
    wait sat on the event loop and /health came back only once the holder had let go."""
    email, jwt = make_user()
    writer = agent(db, email)
    assert client.get(f"{API}/categories/", headers=writer.headers).status_code == 200  # last_used_at is fresh: the upload waits at the lock of its write, not at verify's refresh

    with lock_held(writer.token.id, seconds=HOLD_SECONDS) as holder:
        thread, outcome = request_in_thread(
            lambda: client.post(
                f"{API}/imports/upload",
                headers=writer.headers,
                files={"file": ("export.csv", _csv([["2026-01-05", "-12.50", "Supermarkt"]]), "text/csv")},
            )
        )
        wait_for_lock_waiters(1)  # the upload's write is in PostgreSQL's wait queue
        started = time.monotonic()
        health = client.get("/health")
        prompt = time.monotonic() - started
        held_while_answering = holder.holding
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the upload did not finish"

    assert health.status_code == 200, health.text
    assert prompt < PROMPT, f"/health took {prompt:.2f}s while the lock holder still held"
    assert held_while_answering, "the holder had let go before /health was answered"
    # The upload itself is unchanged: it went through once the lock was free.
    response = outcome["response"]
    assert response.status_code == 202, response.text
    assert response.json()["filename"] == "export.csv"
    assert client.get(f"{API}/imports/{response.json()['id']}", headers=auth(jwt)).json()["status"] == "completed"


def test_a_keyed_upload_being_hashed_does_not_stall_other_requests(client, make_user, db, monkeypatch):
    """A write that carries an Idempotency-Key has its body hashed before the app runs: the chunks joined, the multipart
    body parsed into its parts, the bytes built and hashed — CPU work in proportion to the body's size. The hash is held
    here at its start, on five megabytes of upload; /health is answered while the hash is still held. Before: the hash
    ran on the event loop and /health came back only once the hash had let go."""
    email, jwt = make_user()
    writer = agent(db, email)
    hashing = threading.Event()
    hashed = threading.Event()
    release = threading.Event()
    real_hash = main.request_hash

    def held_hash(method, path, query, body):
        hashing.set()
        release.wait(HOLD_SECONDS)
        hashed.set()
        return real_hash(method, path, query, body)

    monkeypatch.setattr(main, "request_hash", held_hash)
    path = f"{API}/imports/upload?skip_rows={SKIPPED_LINES}"
    thread, outcome = request_in_thread(
        lambda: client.post(path, headers=with_key(writer.headers), files={"file": ("export.csv", _megabytes_then_a_row(), "text/csv")})
    )
    assert hashing.wait(TIMEOUT), "the upload never came to its hash"
    started = time.monotonic()
    health = client.get("/health")
    prompt = time.monotonic() - started
    held_while_answering = not hashed.is_set()
    release.set()
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the upload did not finish"

    assert health.status_code == 200, health.text
    assert prompt < PROMPT, f"/health took {prompt:.2f}s while the hash was still held"
    assert held_while_answering, "the hash had let go before /health was answered"
    # The upload itself is unchanged: hashed for real, answered, its answer stored under the key.
    response = outcome["response"]
    assert response.status_code == 202, response.text
    assert client.get(f"{API}/imports/{response.json()['id']}", headers=auth(jwt)).json()["status"] == "completed"
    row, = keys(db, writer.token.id)
    assert (row.response_status, row.response_body) == (202, response.json())
    assert row.request_hash == hash_of("POST", path, hashed_body(response.request.headers["content-type"], response.request.content))
