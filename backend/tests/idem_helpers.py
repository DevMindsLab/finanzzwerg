"""Shared pieces of the Idempotency-Key tests: a key on an agent's headers, the key rows, a row written by hand for
a request the test is about to send, and a clock the test moves."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import IdempotencyKey
from app.services.idempotency_service import idempotency_service, request_hash
from helpers import API

HEADER = "Idempotency-Key"
JSON = {"Content-Type": "application/json"}
KEY = "run-0001"


def with_key(headers: dict, key: str = KEY) -> dict:
    """The headers with the key added."""
    return {**headers, HEADER: key}


def post_body(client, path: str, body: bytes, headers: dict):
    """A POST whose body is exactly `body`, so the test knows what was hashed."""
    return client.post(path, headers={**headers, **JSON}, content=body)


def keys(db, token_id: int | None = None) -> list[IdempotencyKey]:
    """The key rows, oldest first, read fresh: the token's only, or everyone's."""
    db.expire_all()
    statement = select(IdempotencyKey).order_by(IdempotencyKey.id)
    if token_id is not None:
        statement = statement.where(IdempotencyKey.api_token_id == token_id)
    return list(db.execute(statement).scalars())


def hash_of(method: str, path: str, body: bytes = b"") -> str:
    """The hash the middleware computes for a request with this method, path (its query included) and body."""
    path, _, query = path.partition("?")
    return request_hash(method, path, query.encode("ascii"), body)


def multipart(boundary: str, *parts: tuple[str, str | None, bytes]) -> tuple[str, bytes]:
    """A multipart/form-data body with this boundary over the parts `(name, file name or None, content)`, and the
    Content-Type header value that goes with it: the bytes a client puts on the wire."""
    chunks = []
    for name, filename, content in parts:
        disposition = f'form-data; name="{name}"' + ("" if filename is None else f'; filename="{filename}"')
        chunks.append(f"--{boundary}\r\nContent-Disposition: {disposition}\r\n\r\n".encode() + content + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _row(writer, key: str, method: str, path: str, body: bytes, created_at: datetime | None) -> IdempotencyKey:
    row = IdempotencyKey(
        user_id=writer.user.id, api_token_id=writer.token.id, key=key, request_hash=hash_of(method, path, body)
    )
    if created_at is not None:
        row.created_at = created_at
    return row


def stored_response(
    db,
    writer,
    *,
    key: str = KEY,
    method: str = "POST",
    path: str = f"{API}/transactions/",
    body: bytes = b"",
    status: int = 201,
    response=None,
) -> IdempotencyKey:
    """A row as a finished request leaves it: the answer stored for a request with this hash."""
    row = _row(writer, key, method, path, body, None)
    row.response_status = status
    row.response_body = response
    db.add(row)
    db.commit()
    return row


def response_less_row(
    db, writer, *, key: str = KEY, method: str = "POST", path: str = f"{API}/transactions/", body: bytes = b"", created_at: datetime
) -> IdempotencyKey:
    """A row as a request leaves it that committed its write and never came to store its answer (a crash in between)."""
    row = _row(writer, key, method, path, body, created_at)
    row.response_status = None
    row.response_body = None
    db.add(row)
    db.commit()
    return row


class Clock:
    """A clock the test moves: starts at the real now, so a row the database stamped now is young."""

    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """The service judges the age of a key row by this clock."""
    clock = Clock()
    monkeypatch.setattr(idempotency_service, "clock", clock)
    return clock
