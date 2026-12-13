"""The CSV upload does its database work off the event loop: an agent's upload that waits for the token's row lock
freezes no other request."""
from __future__ import annotations

import csv
import io
import time

import pytest

from agent_helpers import agent
from helpers import API, auth
from lock_helpers import TIMEOUT, lock_held, request_in_thread, wait_for_lock_waiters

# The holder lets go by itself after this long, so the test ends on code that stalls the loop instead of hanging.
HOLDER_SECONDS = 6.0
# What counts as answered promptly: a third of the holder's span. The stalled loop answers only after the holder.
PROMPT = HOLDER_SECONDS / 3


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


def test_an_agent_upload_waiting_for_the_lock_does_not_stall_other_requests(client, make_user, db):
    """Another write of the same token holds the lock; the agent's upload waits for it in the database. An unrelated
    request — /health, no auth, no database — is answered while the holder still holds. Before: the upload's lock
    wait sat on the event loop and /health came back only once the holder had let go."""
    email, jwt = make_user()
    writer = agent(db, email)
    assert client.get(f"{API}/categories/", headers=writer.headers).status_code == 200  # last_used_at is fresh: the upload waits at the lock of its write, not at verify's refresh

    with lock_held(writer.token.id, seconds=HOLDER_SECONDS) as holder:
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
