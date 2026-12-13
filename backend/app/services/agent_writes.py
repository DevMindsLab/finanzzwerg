"""The write path of an agent token: the change and its audit rows in ONE transaction, one write at a time.

Services commit by themselves. For an agent request the router hands them a
session whose `commit()` only flushes (`agent_transaction`), adds the audit
rows, and commits once; any exception rolls the whole write back. The
transaction starts by locking the token's row (`lock_token`), so the writes of
one token run one after another and each counts the rows the last one
committed. The capture helpers turn a row into plain data (amounts as decimal
strings, dates as ISO) for the `before` and `after` of an entry: every field
the API can set, plus what a restore of a deleted row needs.

The routers read the row a write touches inside the transaction, after the
lock, so that limits and before-states judge the row as it is committed when
the write is serialized — and so that a refusal raised there rolls the key row
back. The lock order — token row first, data rows after —
is also that of an account deletion (`auth_service.delete_account`), so the
two cannot wait for each other.

The `Idempotency-Key` of a write is claimed right after the lock, in the same
transaction (`idempotency_service.claim`): two requests with one key wait for
each other on the lock, the key row is written with the change, and a replay
or a refusal ends the transaction like any exception — nothing is left behind.
The row's id reaches the context only once the transaction committed: the
middleware ends the row (stored answer, released key) only for the request
whose transaction committed it. A refusal a route answers after the block must
mean that nothing was written (`agent_transaction`), which is what the release
of a 4xx relies on; the create routes therefore look their names up inside the
block, like every other check.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.api_token import ApiToken
from app.services.audit_service import audit_service
from app.services.idempotency_service import idempotency_service
from app.services.token_service import has_valid_scopes

if TYPE_CHECKING:
    from fastapi import Request

    from app.api.deps import AuthContext
    from app.models.budget import Budget
    from app.models.category import Category
    from app.models.csv_preset import CSVPreset
    from app.models.rule import Rule
    from app.models.transaction import Transaction


def _amount(value: Decimal) -> str:
    return str(Decimal(value).quantize(Decimal("0.01")))


def capture_transaction(txn: Transaction) -> dict:
    # hash, import_job_id and raw_data are not settable through the API, but a deleted imported row can only be
    # restored whole with them: the first two so that a re-import still skips it, the last so that it keeps its raw line.
    return {
        "date": txn.date.isoformat(),
        "amount": _amount(txn.amount),
        "description": txn.description,
        "category_id": txn.category_id,
        "status": txn.status.value,
        "hash": txn.hash,
        "import_job_id": txn.import_job_id,
        "raw_data": None if txn.raw_data is None else dict(txn.raw_data),
    }


def capture_rule(rule: Rule) -> dict:
    return {
        "name": rule.name,
        "pattern": rule.pattern,
        "match_type": rule.match_type.value,
        "category_id": rule.category_id,
        "is_active": rule.is_active,
        "priority": rule.priority,
    }


def capture_category(category: Category) -> dict:
    return {
        "name": category.name,
        "color": category.color,
        "icon": category.icon,
        "is_income": category.is_income,
        "is_default": category.is_default,
    }


def capture_budget(budget: Budget) -> dict:
    return {"amount": _amount(budget.amount), "category_id": budget.category_id}


def capture_preset(preset: CSVPreset) -> dict:
    return {"name": preset.name, "profile": dict(preset.profile or {}), "is_default": preset.is_default}


class FlushOnlySession:
    """What the services see during an agent write: their `commit()` only flushes, everything else is the real session's."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def commit(self) -> None:
        self._session.flush()

    def __getattr__(self, name: str):
        if name == "_session":
            raise AttributeError(name)
        return getattr(self._session, name)


@contextmanager
def agent_transaction(db: Session, ctx: AuthContext) -> Iterator[FlushOnlySession]:
    """The transaction of one agent write: the token's row locked first, the Idempotency-Key (if any) claimed right
    after it, then the flush-only view of `db`, committed once after the audit rows, rolled back on any exception
    (which releases the lock too).

    After the commit the key row's id is handed to the context (`IdempotencyClaim.row_id`): a request that was
    rolled back never owns the row it claimed.

    The invariant the release of a key row relies on (idempotency_service.release; the middleware in app.main
    applies it to a 4xx): a 4xx answered after this block means that nothing was written — the route looked
    something up inside the block, found nothing, committed the key row alone and raised after the block, as the
    four 404 routes do. A route that writes inside the block must not raise a 4xx afterwards: the write would
    stand while the key row is released, and a retry with the same key would write a second time. A refusal
    belongs inside the block, where the rollback undoes the write and the key row together (the limits, the
    taken names of the create routes, the ownership of a budget's category).
    """
    try:
        lock_token(db, ctx)
        row_id = idempotency_service.claim(db, ctx)
        yield FlushOnlySession(db)
        db.commit()
        if ctx.idempotency is not None:
            ctx.idempotency.row_id = row_id
    except BaseException:
        db.rollback()
        raise


def _refused(detail: str) -> HTTPException:
    """The auth path's 401 (`app.api.deps._unauthorized`): its text and its header, for a token that stopped being valid."""
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"})


def lock_token(db: Session, ctx: AuthContext) -> ApiToken:
    """The acting token's row, locked until this transaction ends, read as it is committed now and judged again.

    `SELECT … FOR UPDATE` on that row: a second write of the same token waits
    here until the first one has committed or rolled back, and only then counts
    the committed rows (a plain `db.get` hands back the identity-map instance
    without any SQL, and takes no lock). The row is read afresh
    (`populate_existing`): the limits judged in this transaction are the ones
    committed at the moment the write is serialized, not the ones `verify`
    loaded before the request waited for the lock. Nothing of the request is
    pending on the row, since the `last_used_at` refresh of `token_service.verify`
    is committed there, before the handler starts.

    The row is judged by the rules of the auth path (`token_service.verify`
    and `get_auth_context`), since the request was authenticated before it
    waited: revoked, expired, a tampered scopes column or gone answers 401
    `Invalid or revoked token.`, paused 401 `Token is paused.` The exception
    ends the transaction (`agent_transaction` rolls back): nothing is written
    and nothing is counted.
    """
    if ctx.token_id is None:
        raise ValueError("Only an agent context with its token row has limits.")
    token = db.execute(
        select(ApiToken).where(ApiToken.id == ctx.token_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    invalid = (
        token is None
        or token.revoked_at is not None
        or (token.expires_at is not None and token.expires_at <= datetime.now(timezone.utc))
        or not has_valid_scopes(token.scopes)
    )
    if invalid:
        raise _refused("Invalid or revoked token.")
    if token.paused_at is not None:
        raise _refused("Token is paused.")
    return token


def agent_token(db: Session, ctx: AuthContext) -> ApiToken:
    """The row of the acting token, for its limits: the one `lock_token` locked and read at the start of the
    transaction (a plain get, no further SQL)."""
    token = None if ctx.token_id is None else db.get(ApiToken, ctx.token_id)
    if token is None:
        raise ValueError("Only an agent context with its token row has limits.")
    return token


def audit_rows(
    db: Session,
    ctx: AuthContext,
    request: Request,
    action: str,
    resource_type: str,
    changes: Iterable[tuple[int, dict | None, dict | None]],
) -> None:
    """One entry per `(resource_id, before, after)`, all with this request's id, in the caller's transaction."""
    for resource_id, before, after in changes:
        audit_service.record(db, ctx, action, resource_type, resource_id, before, after, request.state.request_id)


class RuleApplyAudit:
    """Handed to the rule engine as `before_change`: it is called right before the engine changes a transaction."""

    def __init__(self) -> None:
        self.changes: list[tuple[Transaction, dict]] = []

    def __call__(self, txn: Transaction) -> None:
        self.changes.append((txn, capture_transaction(txn)))

    def rows(self) -> list[tuple[int, dict, dict]]:
        """`(id, before, after)` for every transaction the engine changed; read after the apply ran."""
        return [(txn.id, before, capture_transaction(txn)) for txn, before in self.changes]
