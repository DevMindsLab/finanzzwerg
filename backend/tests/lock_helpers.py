"""Pieces of the tests on the lock an agent write takes on its token's row (agent_writes.lock_token):
a request held at a chosen statement, a session that holds the lock, and a look at who waits in the database."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app.database import SessionLocal, engine
from app.models.api_token import ApiToken

# Seconds. Every wait fails the test when it passes, instead of hanging.
TIMEOUT = 10.0


def is_count(statement: str) -> bool:
    """check_daily_writes counting the token's rows of the day."""
    return "count(" in statement and "FROM audit_log" in statement


def is_lock(statement: str) -> bool:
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
        if self.a_counted.is_set() and not self.release_a.is_set() and is_lock(statement):
            self.b_arrived.set()

    def after_cursor_execute(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if not is_count(statement):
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


@contextmanager
def a_held_after_its_count():
    """A listening Rendezvous; A is let go at the end, whatever became of the test."""
    rendezvous = Rendezvous()
    event.listen(engine, "before_cursor_execute", rendezvous.before_cursor_execute)
    event.listen(engine, "after_cursor_execute", rendezvous.after_cursor_execute)
    try:
        yield rendezvous
    finally:
        rendezvous.release_a.set()
        event.remove(engine, "before_cursor_execute", rendezvous.before_cursor_execute)
        event.remove(engine, "after_cursor_execute", rendezvous.after_cursor_execute)


def request_in_thread(call):
    """Runs `call` (one TestClient request) in its own thread: the thread and the dict that receives its response."""
    outcome: dict = {}

    def run() -> None:
        outcome["response"] = call()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def lock_is_free(db: Session, token_id: int) -> None:
    """Takes the row's lock with NOWAIT and lets go at once: a transaction that still holds it makes this raise, not wait."""
    db.rollback()
    db.query(ApiToken).filter(ApiToken.id == token_id).with_for_update(nowait=True).one()
    db.rollback()


class LockHolder(threading.Thread):
    """A session that holds the token's row lock from `locked` on until `release()` — or until `seconds` have
    passed, so that a test of code which never answers ends by itself."""

    def __init__(self, token_id: int, seconds: float = TIMEOUT) -> None:
        super().__init__(daemon=True)
        self.token_id = token_id
        self.seconds = seconds
        self.locked = threading.Event()
        self._release = threading.Event()

    def run(self) -> None:
        with SessionLocal() as session:
            session.execute(select(ApiToken).where(ApiToken.id == self.token_id).with_for_update())
            self.locked.set()
            self._release.wait(self.seconds)
            session.rollback()

    def release(self) -> None:
        self._release.set()

    @property
    def holding(self) -> bool:
        """Still inside its locked span: neither released nor timed out."""
        return self.is_alive() and self.locked.is_set() and not self._release.is_set()


@contextmanager
def lock_held(token_id: int, seconds: float = TIMEOUT):
    """A LockHolder that has taken the lock; released and joined at the end, whatever became of the test."""
    holder = LockHolder(token_id, seconds)
    holder.start()
    try:
        assert holder.locked.wait(TIMEOUT), "the holder never locked the token's row"
        yield holder
    finally:
        holder.release()
        holder.join(TIMEOUT)


def lock_waiters() -> int:
    """Sessions of this test database that wait for a lock in PostgreSQL right now (pg_stat_activity)."""
    with SessionLocal() as session:
        return session.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            )
        ).scalar_one()


def wait_for_lock_waiters(count: int, timeout: float = TIMEOUT) -> None:
    """Returns once `count` sessions of this database wait for a lock: each of them is in PostgreSQL's wait queue."""
    deadline = time.monotonic() + timeout
    while lock_waiters() < count:
        if time.monotonic() > deadline:
            raise AssertionError(f"{count} session(s) were expected to wait for a lock, {lock_waiters()} do")
        time.sleep(0.01)
