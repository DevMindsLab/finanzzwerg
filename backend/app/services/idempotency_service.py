"""The `Idempotency-Key` of an agent's write: the hash of the request, the decision under the token's lock, the stored answer.

A write that carries the key is made once per token and key. The decision is taken in the write's transaction,
right after the token's row lock (agent_writes.agent_transaction): two requests with one key wait for each other
there. The first inserts the key's row with the write; a retry with the same request finds the row and answers
the stored answer (`IdempotentReplay`), one with another request answers 422 `idempotency_conflict`, one that
finds a row without an answer answers 409 `idempotency_in_progress` until the row is 24 hours old, then takes it
over. Only a successful answer is stored (the middleware in app.main, once the last of its bytes was sent): a
failed write rolled back with its row, a refused one never wrote one, and the same key can be retried either way.

What the key does not promise: that a 5xx or a timeout means nothing was written. A write whose transaction
committed and whose answer never got stored — the request died after the commit, the storing failed, the answer
was not JSON (`store`) — leaves its row without an answer: the key answers 409 until the row is 24 hours old,
and from then on the take-over runs the write AGAIN. So after a 5xx or a timeout an agent reads the resource
first (a listing, a lookup by name) before it reuses the key or sends the write anew; only a retry that answers
the stored answer (`Idempotent-Replayed: true`) proves that the write happened exactly once.

The hash covers the method, the path with its query string and the body; a multipart body by its parts, never
by its boundary (`hashed_body`). The clock is an attribute, so a test can move the 24 hours.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from python_multipart import MultipartParser
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import parse_options_header
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.models.idempotency_key import IdempotencyKey

if TYPE_CHECKING:
    from app.api.deps import AuthContext

logger = logging.getLogger(__name__)

HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotent-Replayed"
KEY_MAX_LENGTH = 128
# How long a key row without an answer holds its key: the request that wrote it may still be running.
IN_PROGRESS_MAX_AGE = timedelta(hours=24)

INVALID_KEY = "invalid_idempotency_key"
INVALID_KEY_DETAIL = "Idempotency-Key must be 1 to 128 printable ASCII characters (33 to 126)."
CONFLICT = "idempotency_conflict"
CONFLICT_DETAIL = "Idempotency-Key was already used for another request."
IN_PROGRESS = "idempotency_in_progress"
IN_PROGRESS_DETAIL = "A request with this Idempotency-Key is still in progress."

# 1 to 128 characters, each a printable ASCII one (33 to 126): no space, no control character, nothing else.
_KEY = re.compile(r"[\x21-\x7e]{1,128}")

def validate_key(key: str) -> str:
    """The key as it is stored, or 422 `invalid_idempotency_key`: 1 to 128 printable ASCII characters (33 to 126)."""
    if not _KEY.fullmatch(key):
        raise ApiError(422, INVALID_KEY, INVALID_KEY_DETAIL)
    return key


def _sized(part: bytes) -> bytes:
    """A part with its length in front, so no part can be read as two."""
    return len(part).to_bytes(8, "big") + part


def request_hash(method: str, path: str, query: bytes, body: bytes) -> str:
    """sha256 (hex) over the method, the path with its query string, and the body (`hashed_body` of a multipart one)."""
    target = path.encode("utf-8") + (b"?" + query if query else b"")
    hasher = hashlib.sha256()
    for part in (method.encode("ascii"), target, body):
        hasher.update(_sized(part))
    return hasher.hexdigest()


def multipart_parts(content_type: str | None, body: bytes) -> list[tuple[bytes, bytes, bytes]] | None:
    """The parts of a multipart/form-data body as `(name, file name, content)`, in their order — what the route reads
    of them (python-multipart, the parser Starlette uses); a part without a name or file name has b"" there. None for
    any other content type, a body without a boundary, or one that does not parse."""
    media_type, options = parse_options_header(content_type)
    boundary = options.get(b"boundary")
    if media_type != b"multipart/form-data" or boundary is None:
        return None
    parts: list[tuple[bytes, bytes, bytes]] = []
    headers: dict[bytes, bytes] = {}
    field = bytearray()
    value = bytearray()
    content = bytearray()
    current: tuple[bytes, bytes] | None = None  # (name, file name) of the part being read

    def on_header_field(data: bytes, start: int, end: int) -> None:
        field.extend(data[start:end])

    def on_header_value(data: bytes, start: int, end: int) -> None:
        value.extend(data[start:end])

    def on_header_end() -> None:
        headers[bytes(field).lower()] = bytes(value)
        field.clear()
        value.clear()

    def on_headers_finished() -> None:
        nonlocal current
        _, disposition = parse_options_header(headers.get(b"content-disposition"))
        current = (disposition.get(b"name", b""), disposition.get(b"filename", b""))
        headers.clear()
        content.clear()

    def on_part_data(data: bytes, start: int, end: int) -> None:
        content.extend(data[start:end])

    def on_part_end() -> None:
        nonlocal current
        if current is not None:
            parts.append((*current, bytes(content)))
        current = None

    parser = MultipartParser(
        boundary,
        {
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
            "on_headers_finished": on_headers_finished,
            "on_part_data": on_part_data,
            "on_part_end": on_part_end,
        },
    )
    try:
        parser.write(body)
        parser.finalize()
    except FormParserError:
        return None
    return parts


def hashed_body(content_type: str | None, body: bytes) -> bytes:
    """What `request_hash` gets as the body: the raw bytes — or, for a multipart/form-data body, its parts: the name,
    the file name and the content of each, in their order, behind a mark.

    A client chooses the boundary anew for every request, and the envelope around the parts is its doing too: neither
    is hashed, so two identical uploads are one request. The parts are hashed as the route reads them; another file
    content, file name or form field is another request. A body that does not parse is hashed as it is (the route
    refuses it in front of any transaction)."""
    parts = multipart_parts(content_type, body)
    if parts is None:
        return body
    return _sized(b"multipart/form-data") + b"".join(_sized(item) for part in parts for item in part)


@dataclass
class IdempotencyClaim:
    """The key one request carries, and the key row its write's transaction committed (`row_id`).

    On the agent's AuthContext. `claim` decides inside the transaction and returns the row's id;
    `agent_transaction` sets `row_id` only once it committed, so a request that was rolled back or
    refused never owns a row: the middleware in app.main stores or releases only a committed one.
    """

    key: str
    request_hash: str
    row_id: int | None = None


class IdempotentReplay(Exception):
    """Not an error: the stored answer of an earlier request with this key and this request hash.

    Raised inside the write's transaction, which rolls back like for any exception; the handler app.main
    registers turns it into the stored status and JSON with `Idempotent-Replayed: true`.
    """

    def __init__(self, status_code: int, body: dict | list | None) -> None:
        super().__init__(f"the stored {status_code}")
        self.status_code = status_code
        self.body = body


class IdempotencyService:
    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self.clock = clock if clock is not None else (lambda: datetime.now(timezone.utc))

    def for_request(self, key: str, request_hash: str) -> IdempotencyClaim:
        """What an agent's write carries: the key (judged here) and the hash of the request."""
        return IdempotencyClaim(key=validate_key(key), request_hash=request_hash)

    def claim(self, db: Session, ctx: AuthContext) -> int | None:
        """The decision for a write with a key, in its transaction and under the token's row lock.

        Returns the id of the key row this transaction writes (None without a key).

        Nothing to do without a key. With one, the token's row for this key decides:
        no row — it is inserted here, with the write (response NULL); a stored answer and the same hash —
        `IdempotentReplay`; a stored answer and another hash — 422 `idempotency_conflict`; no answer and
        24 hours old or more — the request takes the row over, whatever its hash (hash replaced, timestamp
        reset, answer NULL), since the request that wrote it is not running any more; no answer, younger
        and another hash — 422 `idempotency_conflict`; no answer, younger and the same hash — 409
        `idempotency_in_progress`. Whatever the outcome, the exception ends the transaction: a refused or
        replayed request leaves nothing behind.
        """
        claim = ctx.idempotency
        if claim is None:
            return
        if ctx.token_id is None:
            raise ValueError("Only an agent context carries a key.")
        row = db.execute(
            select(IdempotencyKey).where(IdempotencyKey.api_token_id == ctx.token_id, IdempotencyKey.key == claim.key)
        ).scalar_one_or_none()
        if row is None:
            row = IdempotencyKey(
                user_id=ctx.user.id,
                api_token_id=ctx.token_id,
                key=claim.key,
                request_hash=claim.request_hash,
                response_status=None,
                response_body=None,
            )
            db.add(row)
            db.flush()  # autoflush is off: the row is written with this transaction, and has its id from here
        elif row.response_status is not None:
            if row.request_hash == claim.request_hash:
                raise IdempotentReplay(row.response_status, row.response_body)
            raise ApiError(422, CONFLICT, CONFLICT_DETAIL)
        elif self.clock() - row.created_at >= IN_PROGRESS_MAX_AGE:
            # The request that wrote the row never came to store its answer and is not running any more: the row
            # belongs to this request now. Its write may have been committed (the module docstring): the take-over
            # repeats it, which is why an agent reads before it reuses a key after a 5xx.
            now = self.clock()
            row.request_hash = claim.request_hash
            row.response_status = None
            row.response_body = None
            row.created_at = now
        elif row.request_hash != claim.request_hash:
            raise ApiError(422, CONFLICT, CONFLICT_DETAIL)
        else:
            raise ApiError(409, IN_PROGRESS, IN_PROGRESS_DETAIL)
        return row.id

    def store(self, db: Session, claim: IdempotencyClaim, status_code: int, body: bytes) -> None:
        """The answer of the request that owns the row — its transaction committed it —, once the last of its bytes was
        sent: the status and the JSON body (None for no body, a 204). Only a row still without an answer is written, in
        a session of its own.

        A body that is not JSON cannot be stored, since the replay answers the stored body as JSON. No route of this
        API answers a 2xx that is not one; should one, the reason is warned about and the row is left as it is —
        without its answer, 409 until the 24 hour take-over repeats the write — instead of the decoder's exception
        ending in the middleware's generic handler.
        """
        try:
            stored = json.loads(body) if body else None
        except ValueError as exc:
            logger.warning(
                "The %d answer for Idempotency-Key %r (row %d) is not JSON (%s) and cannot be stored; the key stays "
                "without its answer, 409 until the 24 hour take-over repeats the write",
                status_code,
                claim.key,
                claim.row_id,
                exc,
            )
            return
        db.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.id == claim.row_id, IdempotencyKey.response_status.is_(None))
            .values(response_status=status_code, response_body=stored)
        )
        db.commit()

    def release(self, db: Session, claim: IdempotencyClaim) -> None:
        """The route refused the request (4xx) after its transaction had committed the row: nothing was written —
        the four routes that answer their 404 after the block looked the row up inside it and found nothing —,
        so the key is free again and the same key can be retried. The invariant is `agent_writes.agent_transaction`'s.
        Never a rolled back row: `row_id` is set only after the commit, so a refusal raised inside the transaction
        (its rollback undid the claim) does not come here, and a refused take-over leaves the stranded row to the
        24 hour rule."""
        db.execute(
            delete(IdempotencyKey).where(IdempotencyKey.id == claim.row_id, IdempotencyKey.response_status.is_(None))
        )
        db.commit()


idempotency_service = IdempotencyService()
