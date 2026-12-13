"""The `Idempotency-Key` of an agent's write: the hash of the request, the decision under the token's lock, the stored answer.

A write that carries the key is made once per token and key. The decision is taken in the write's transaction,
right after the token's row lock (agent_writes.agent_transaction): two requests with one key wait for each other
there. The first inserts the key's row with the write; a retry with the same request finds the row and answers
the stored answer (`IdempotentReplay`), one with another request answers 422 `idempotency_conflict`, one that
finds a row without an answer answers 409 `idempotency_in_progress` until the row is 24 hours old, then takes it
over. Only a successful answer is stored (the middleware in app.main, after the route answered): a failed write
rolled back with its row, a refused one never wrote one, and the same key can be retried either way.

The hash covers the method, the path with its query string and the body. The clock is an attribute, so a
test can move the 24 hours.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.models.idempotency_key import IdempotencyKey

if TYPE_CHECKING:
    from app.api.deps import AuthContext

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


def request_hash(method: str, path: str, query: bytes, body: bytes) -> str:
    """sha256 (hex) over the method, the path with its query string, and the body.

    Each part is written with its length in front, so no part can be read as two.
    """
    target = path.encode("utf-8") + (b"?" + query if query else b"")
    hasher = hashlib.sha256()
    for part in (method.encode("ascii"), target, body):
        hasher.update(len(part).to_bytes(8, "big"))
        hasher.update(part)
    return hasher.hexdigest()


@dataclass
class IdempotencyClaim:
    """The key one request carries, and the key row its write's transaction claimed (`row_id`, None until then).

    On the agent's AuthContext. The transaction that claims the row sets `row_id`; the middleware reads it after
    the route answered and stores the answer only for the request that owns the row.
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

    def claim(self, db: Session, ctx: AuthContext) -> None:
        """The decision for a write with a key, in its transaction and under the token's row lock.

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
            # The request that wrote the row never came to store its answer and is not running any more:
            # the row belongs to this request now.
            now = self.clock()
            row.request_hash = claim.request_hash
            row.response_status = None
            row.response_body = None
            row.created_at = now
        elif row.request_hash != claim.request_hash:
            raise ApiError(422, CONFLICT, CONFLICT_DETAIL)
        else:
            raise ApiError(409, IN_PROGRESS, IN_PROGRESS_DETAIL)
        claim.row_id = row.id


idempotency_service = IdempotencyService()
