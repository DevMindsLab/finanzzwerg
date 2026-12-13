"""Undo for what an agent token did: one request is one unit, undone as a whole, atomically.

A unit is the set of audit rows of one token with one request_id and one created_at: a
request writes its rows in one transaction and `now()` is that transaction's time, so they
share it to the microsecond, and a client that reuses an X-Request-ID does not glue separate
requests together (pinned by tests/test_agent_undo.py). The capture dicts the agent write
paths stored (`agent_writes.capture_*`) are the states: `after` is what the row must still
look like, `before` is what comes back.

The inverse of one row:
- an update row (before and after): the row must exist and equal `after`; every field of
  `before` is written back;
- a create row (no before): the row must exist and equal `after`; it is deleted. A created
  category must have lost every reference (transaction, rule, budget) again;
- a delete row (no after): no row with that id may exist, the unique constraints must hold (for a
  transaction: no row of the user with its hash, since a line the user has again would come back
  as a visible duplicate), the parents must exist; the row is inserted again with its old primary
  key and the user_id of the before-state.

Inside a unit the order respects the foreign keys: created rows first (deleted, newest
first), then the deleted rows parents first (the category before its rules, its budget and
the links of its transactions), then the update rows; among rows of the same kind the newest
first.

One transaction: the token row is locked first (the lock an agent write takes first of all,
so a write of that token waits and reads the restored rows afterwards), then the data rows the
undo compares: per table in one statement, ascending by id, before the first write and whatever
the order of the units (the order of a bulk write, which updates ascending ids, and the table
order of an account deletion, so none of the three takes a row the other holds while waiting for
one the other wants). A user editing the same row at that moment waits for that lock, and the
row is judged after the wait. Every check runs before the first write; a conflict raises, the
transaction rolls back and nothing changes.

An undone unit gets one `audit.undo` row (actor user, resource_id the unit's oldest row,
after.undone_entry_ids the unit's rows ascending) and, on every row of the unit, `undone_at`
(one timestamp for the unit) and `undone_by_entry_id` (that row). The original rows stay,
so the daily limit keeps counting them.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

from fastapi import status
from sqlalchemy import func, insert, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.models import Budget, Category, CSVPreset, ImportJob, MatchType, Rule, Transaction, TransactionStatus
from app.models.api_token import ApiToken
from app.models.audit_log import AuditLog
from app.services import agent_writes

if TYPE_CHECKING:
    from fastapi import Request

    from app.api.deps import AuthContext

# Every agent action with an inverse. `import.start` only starts a background job and has no
# before-state; `audit.undo` rows are the user's and never belong to an agent unit.
UNDOABLE_ACTIONS = frozenset(
    {
        "transaction.create",
        "transaction.update",
        "transaction.categorize",
        "transaction.delete",
        "rule.create",
        "rule.update",
        "rule.delete",
        "category.create",
        "category.update",
        "category.delete",
        "budget.create",
        "budget.update",
        "budget.delete",
        "preset.create",
        "preset.update",
        "preset.delete",
    }
)
MODEL_BY_TYPE = {"transaction": Transaction, "rule": Rule, "category": Category, "budget": Budget, "preset": CSVPreset}
# The data rows are locked table by table in this order, that of an account deletion (auth_service.delete_account:
# dependents before the categories), the other writer that takes rows of several tables in one transaction.
LOCK_ORDER = (Transaction, Rule, Budget, CSVPreset, Category)
# Deleted parents before deleted children: a rule, a budget and a transaction link all need their category back
# first. Kinds without such a constraint share the last rank.
DELETE_ORDER = {"category": 0, "rule": 1, "budget": 2}
UNDO_ACTION = "audit.undo"
NOT_FOUND = "Entry not found."
NOT_UNDOABLE = "This entry cannot be undone."
ALREADY_UNDONE = "This entry was already undone."


class NotUndoable(Exception):
    """The unit has no inverse in principle (an action without one)."""


class AlreadyUndone(Exception):
    """The unit was undone before."""


class UndoConflict(Exception):
    """A row of the unit is no longer in the state the action left it in; names the entry whose row changed."""

    def __init__(self, entry_id: int, reason: str) -> None:
        super().__init__(f"Entry {entry_id} cannot be undone: {reason}.")
        self.entry_id = entry_id


ROW_CHANGED = "the row changed since"


@dataclass(frozen=True)
class Unit:
    """The audit rows of one agent request, oldest first."""

    rows: list[AuditLog]

    @property
    def oldest(self) -> AuditLog:
        return self.rows[0]

    @property
    def undone(self) -> bool:
        return any(row.undone_at is not None for row in self.rows)

    @property
    def undoable(self) -> bool:
        return all(row.action in UNDOABLE_ACTIONS for row in self.rows)


def entry_undoable(entry: AuditLog) -> bool:
    """For the listing, from the loaded columns alone: an agent row of an action that has an inverse.
    It stays true once the unit was undone (`undone_at` says that it was)."""
    return entry.actor == "agent" and entry.action in UNDOABLE_ACTIONS


def load_unit(db: Session, entry: AuditLog) -> Unit:
    """The rows of the unit `entry` belongs to: same user, same token, same request_id (null is a value here),
    same created_at; agents only, oldest first."""
    rows = db.execute(
        select(AuditLog)
        .where(
            AuditLog.user_id == entry.user_id,
            AuditLog.actor == "agent",
            AuditLog.api_token_id.is_not_distinct_from(entry.api_token_id),
            AuditLog.request_id.is_not_distinct_from(entry.request_id),
            AuditLog.created_at == entry.created_at,
        )
        .order_by(AuditLog.id)
        .execution_options(populate_existing=True)  # read afresh under the token lock, not from the identity map
    ).scalars()
    return Unit(list(rows))


def group_units(rows: list[AuditLog]) -> list[Unit]:
    """The units among agent audit rows: by token, request_id and created_at, each oldest row first."""
    groups: dict[tuple, list[AuditLog]] = {}
    for row in rows:
        groups.setdefault((row.api_token_id, row.request_id, row.created_at), []).append(row)
    return [Unit(sorted(group, key=lambda row: row.id)) for group in groups.values()]


# Sentinels for the NULL-safe unit key: api_token_id is a positive integer, request_id matches ^[A-Za-z0-9_-]{8,64}$
# when set, so -1 and "" stand for "null" inside a tuple comparison (IN never matches NULL).
_UNIT_KEY = tuple_(func.coalesce(AuditLog.api_token_id, -1), func.coalesce(AuditLog.request_id, ""), AuditLog.created_at)


def unit_key(row: AuditLog) -> tuple:
    return (row.api_token_id if row.api_token_id is not None else -1, row.request_id if row.request_id is not None else "", row.created_at)


def units_since(db: Session, user_id: int, audit_id: int) -> list[Unit]:
    """Every agent unit of the user with a row whose id is `audit_id` or a higher one, newest unit first (by its
    newest row). A unit counts as a whole even when `audit_id` points into its middle: the rows at or above
    `audit_id` name the units, and every row of those units is loaded, the older ones below `audit_id` included."""
    agents = select(AuditLog).where(AuditLog.user_id == user_id, AuditLog.actor == "agent")
    reaching = db.execute(agents.where(AuditLog.id >= audit_id)).scalars().all()
    if not reaching:
        return []
    rows = db.execute(
        agents.where(_UNIT_KEY.in_([unit_key(row) for row in reaching]))
        .order_by(AuditLog.id)
        .execution_options(populate_existing=True)  # under the token locks: the markers as committed now
    ).scalars()
    return sorted(group_units(list(rows)), key=lambda unit: unit.rows[-1].id, reverse=True)


def ordered_rows(unit: Unit) -> list[AuditLog]:
    """Execution order of a unit's rows: created rows (newest first), deleted rows parents first (newest first
    within a kind), update rows newest first."""

    def rank(entry: AuditLog) -> tuple:
        if entry.after is None:
            return (1, DELETE_ORDER.get(entry.resource_type, 3), -entry.id)
        if entry.before is None:
            return (0, 0, -entry.id)
        return (2, 0, -entry.id)

    return sorted(unit.rows, key=rank)


# ── Reading and judging rows ──────────────────────────────────────────────────


def lock_rows(db: Session, user_id: int, units: list[Unit]) -> None:
    """Every data row the units compare (their update and create rows: those that must exist), locked before the first
    write: per table one statement, ascending by id, whatever the order of the units and of their rows. A bulk write of
    another token updates ascending ids too, and the tables go in the order of an account deletion, so an undo and
    either of them never hold a row the other waits for while waiting for one the other holds. The rows are read as
    they are committed now: the checks that follow judge exactly what was locked. A deleted row to be inserted again
    is not there to lock; its checks are reads."""
    ids: dict[type, set[int]] = {}
    for unit in units:
        for entry in unit.rows:
            if entry.after is not None:
                ids.setdefault(MODEL_BY_TYPE[entry.resource_type], set()).add(_row_id(entry))
    for model in LOCK_ORDER:
        if ids.get(model):
            db.execute(
                select(model)
                .where(model.id.in_(sorted(ids[model])), model.user_id == user_id)
                .order_by(model.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )


def _load(db: Session, model, row_id: int, user_id: int):
    """The user's row by id, locked since `lock_rows` and read as it was locked: the state the undo judges."""
    return db.execute(select(model).where(model.id == row_id, model.user_id == user_id)).scalar_one_or_none()


def _exists(db: Session, model, row_id: int, restoring: frozenset = frozenset()) -> bool:
    """Whether a row with that id exists. `restoring` names the `(model, id)` pairs the unit restores itself:
    their inserts come after every check, so a check sees them ahead."""
    return (model, row_id) in restoring or db.execute(select(model.id).where(model.id == row_id)).scalar_one_or_none() is not None


def _capture(model, obj) -> dict:
    capture = {
        Transaction: agent_writes.capture_transaction,
        Rule: agent_writes.capture_rule,
        Category: agent_writes.capture_category,
        Budget: agent_writes.capture_budget,
        CSVPreset: agent_writes.capture_preset,
    }[model]
    return capture(obj)


def _taken(db: Session, model, user_id: int, state: dict) -> str | None:
    """Why the unique constraint of a restored row would not hold, or None. For a transaction the hash is that constraint
    in practice: the import skips a line whose hash the user has, so a restored row whose hash the user has again would be
    a duplicate that no import ever resolves."""
    if model is Category and _exists_by(db, Category, user_id, Category.name == state["name"]):
        return "a category of that name exists"
    if model is Budget and _exists_by(db, Budget, user_id, Budget.category_id == state["category_id"]):
        return "a budget for that category exists"
    if model is CSVPreset and _exists_by(db, CSVPreset, user_id, CSVPreset.name == state["name"]):
        return "a preset of that name exists"
    if model is Transaction and state.get("hash") is not None and _exists_by(db, Transaction, user_id, Transaction.hash == state["hash"]):
        return "a transaction with that hash exists"
    return None


def _exists_by(db: Session, model, user_id: int, condition) -> bool:
    return db.execute(select(model.id).where(model.user_id == user_id, condition)).scalar_one_or_none() is not None


def _check_parents(db: Session, entry: AuditLog, model, state: dict, restoring: frozenset) -> None:
    """A category a written-back or restored row points at must exist; so must the import job of a transaction.
    The unit's own restorations count as existing: their inserts run first."""
    category_id = None if model is CSVPreset else state.get("category_id")
    if category_id is not None and not _exists(db, Category, category_id, restoring):
        raise UndoConflict(entry.id, "its category is gone")
    if model is Transaction and state.get("import_job_id") is not None and not _exists(db, ImportJob, state["import_job_id"], restoring):
        raise UndoConflict(entry.id, "its import job is gone")


def _state(entry: AuditLog, which: str) -> dict:
    """`before` or `after` as a dict: an agent write always stores the state of a row it changed. A row without
    it (a direct DB write) cannot be judged, which is a conflict, not a 500."""
    state = getattr(entry, which)
    if not isinstance(state, dict):
        raise UndoConflict(entry.id, "its recorded state is missing")
    return state


def _row_id(entry: AuditLog) -> int:
    try:
        return int(entry.resource_id) if entry.resource_id is not None else 0
    except ValueError:
        return -1


def _check_row(db: Session, user_id: int, entry: AuditLog, restoring: frozenset):
    """Judge the row of one entry, locked before by `lock_rows`; returns the loaded row for the write phase (None for a
    delete row)."""
    model = MODEL_BY_TYPE[entry.resource_type]
    row_id = _row_id(entry)
    before, after = entry.before, entry.after
    if after is None:
        # Deleted: nothing with that id may exist, the unique constraint and the parents must hold.
        state = _state(entry, "before")
        if _exists(db, model, row_id):
            raise UndoConflict(entry.id, "a row with that id exists")
        reason = _taken(db, model, user_id, state)
        if reason is not None:
            raise UndoConflict(entry.id, reason)
        _check_parents(db, entry, model, state, restoring)
        return None
    state = _state(entry, "after")
    obj = _load(db, model, row_id, user_id)
    if obj is None:
        raise UndoConflict(entry.id, "the row is gone")
    if _capture(model, obj) != state:
        raise UndoConflict(entry.id, ROW_CHANGED)
    if before is None:
        if model is Category and _category_referenced(db, row_id):
            raise UndoConflict(entry.id, "a transaction, rule or budget references it")
    else:
        _check_parents(db, entry, model, _state(entry, "before"), restoring)
    return obj


def _category_referenced(db: Session, category_id: int) -> bool:
    for model in (Transaction, Rule, Budget):
        if db.execute(select(model.id).where(model.category_id == category_id)).scalar_one_or_none() is not None:
            return True
    return False


def check_unit(db: Session, user_id: int, unit: Unit) -> list:
    """Every check of the unit, before its first write (the rows were locked before by `lock_rows`): judge each row the
    unit touches. Returns `(entry, loaded row)` pairs in execution order for the write phase."""
    restoring = frozenset(
        (MODEL_BY_TYPE[entry.resource_type], _row_id(entry)) for entry in unit.rows if entry.after is None and entry.before is not None
    )
    return [(entry, _check_row(db, user_id, entry, restoring)) for entry in ordered_rows(unit)]


# ── The inverse ───────────────────────────────────────────────────────────────


def _typed(field: str, value):
    """A captured value back in the type the column holds."""
    if field == "amount":
        return Decimal(value)
    if field == "date":
        return date.fromisoformat(value)
    if field == "status":
        return TransactionStatus(value)
    if field == "match_type":
        return MatchType(value)
    if field == "profile":
        return dict(value)
    return value


def _write(db: Session, user_id: int, entry: AuditLog, obj) -> None:
    """Apply the inverse of one judged row."""
    model = MODEL_BY_TYPE[entry.resource_type]
    if entry.after is None:
        # Back with its old primary key: an INSERT, since the id is exactly the old one.
        state = _state(entry, "before")
        values = {field: _typed(field, value) for field, value in state.items()}
        db.execute(insert(model).values(id=_row_id(entry), user_id=user_id, **values))
    elif entry.before is None:
        db.delete(obj)
    else:
        for field, value in _state(entry, "before").items():
            setattr(obj, field, _typed(field, value))
    db.flush()


def apply_unit(db: Session, ctx: AuthContext, unit: Unit, request_id: str) -> AuditLog:
    """Write the inverse of every judged row of the unit, then the unit's audit.undo row and its markers.

    Every check ran before the first write, so an IntegrityError at a write is a row that changed between its check and
    its write (a unique key taken meanwhile, a parent removed): a conflict naming the entry whose write failed, in the
    shape of the checks' conflicts; the route rolls back, nothing of the unit remains. The unit's own audit row cannot
    violate a constraint unless the user vanished under the running undo; that one names the unit's oldest entry."""
    try:
        for entry, obj in check_unit(db, ctx.user.id, unit):
            try:
                _write(db, ctx.user.id, entry, obj)
            except IntegrityError as exc:
                raise UndoConflict(entry.id, ROW_CHANGED) from exc
        marked_at = datetime.now(timezone.utc)
        undo_entry = AuditLog(
            user_id=ctx.user.id,
            actor="user",
            api_token_id=None,
            action=UNDO_ACTION,
            resource_type="audit",
            resource_id=str(unit.oldest.id),
            before=None,
            after={"undone_entry_ids": [row.id for row in unit.rows]},
            request_id=request_id,
        )
        db.add(undo_entry)
        db.flush()
        db.execute(
            update(AuditLog)
            .where(AuditLog.id.in_([row.id for row in unit.rows]))
            .values(undone_at=marked_at, undone_by_entry_id=undo_entry.id)
        )
        db.flush()
        return undo_entry
    except IntegrityError as exc:
        raise UndoConflict(unit.oldest.id, ROW_CHANGED) from exc


def lock_tokens(db: Session, token_ids: list[int | None]) -> None:
    """Lock the tokens' rows, ascending id, the lock an agent write takes first of all, so a write of one of
    those tokens waits until the undo has committed or rolled back. A token that is gone left its rows with a
    null api_token_id: nothing to lock."""
    ids = sorted({token_id for token_id in token_ids if token_id is not None})
    if ids:
        db.execute(select(ApiToken).where(ApiToken.id.in_(ids)).order_by(ApiToken.id).with_for_update())


def require_rows(unit: Unit) -> Unit:
    """A unit without rows is one whose entries were read and then vanished, between the read and the lock (an account
    deletion committed in between, the only way): nothing of the entry is left, which is the 404 of the routes."""
    if not unit.rows:
        raise ApiError(status.HTTP_404_NOT_FOUND, "not_found", NOT_FOUND)
    return unit


def as_http_error(exc: Exception) -> Exception:
    """The service's own exceptions as the answers of the routes; anything else stays as it is."""
    if isinstance(exc, NotUndoable):
        return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "not_undoable", NOT_UNDOABLE)
    if isinstance(exc, AlreadyUndone):
        return ApiError(status.HTTP_409_CONFLICT, "already_undone", ALREADY_UNDONE)
    if isinstance(exc, UndoConflict):
        return ApiError(status.HTTP_409_CONFLICT, "undo_conflict", str(exc))
    return exc


def undo_entry(db: Session, ctx: AuthContext, request: Request, entry_id: int) -> dict:
    """POST /audit/{id}/undo: the unit the entry belongs to, as a whole. Commits once; nothing changes on any error."""
    entry = db.execute(select(AuditLog).where(AuditLog.id == entry_id, AuditLog.user_id == ctx.user.id)).scalar_one_or_none()
    if entry is None:
        raise ApiError(status.HTTP_404_NOT_FOUND, "not_found", NOT_FOUND)
    if entry.actor != "agent":
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "not_undoable", NOT_UNDOABLE)
    try:
        # The lock first, then the unit read afresh under it: a second undo of the same unit that waited here
        # sees the markers the first one committed (already undone), not the rows from before the wait.
        lock_tokens(db, [entry.api_token_id])
        unit = require_rows(load_unit(db, entry))
        if unit.undone:
            raise AlreadyUndone()
        if not unit.undoable:
            raise NotUndoable()
        lock_rows(db, ctx.user.id, [unit])
        apply_unit(db, ctx, unit, request.state.request_id)
        db.commit()
    except BaseException as exc:
        db.rollback()
        raise as_http_error(exc) from exc
    return {"undone": 1, "skipped": 0}


def undo_since(db: Session, ctx: AuthContext, request: Request, audit_id: int) -> dict:
    """POST /audit/undo-since: every agent unit of the caller with a row of that id or a higher one, newest unit
    first, all in one transaction. A conflict anywhere rolls back everything and names the entry; `undone`
    counts the units undone, `skipped` the ones already undone or not undoable in principle."""
    anchor = db.execute(select(AuditLog).where(AuditLog.id == audit_id, AuditLog.user_id == ctx.user.id)).scalar_one_or_none()
    if anchor is None:
        raise ApiError(status.HTTP_404_NOT_FOUND, "not_found", NOT_FOUND)
    undone = skipped = 0
    try:
        # The units are named before the lock (which token rows to lock); then they are read afresh under it, so a
        # unit undone meanwhile is judged by what is committed now. Every row the pending units compare is locked
        # before the first of them is written, whatever their order.
        units = units_since(db, ctx.user.id, audit_id)
        lock_tokens(db, [unit.rows[0].api_token_id for unit in units])
        units = units_since(db, ctx.user.id, audit_id)
        pending = []
        for unit in units:
            require_rows(unit)
            if unit.undone or not unit.undoable:
                skipped += 1
            else:
                pending.append(unit)
        lock_rows(db, ctx.user.id, pending)
        for unit in pending:
            apply_unit(db, ctx, unit, request.state.request_id)
            undone += 1
        db.commit()
    except BaseException as exc:
        db.rollback()
        raise as_http_error(exc) from exc
    return {"undone": undone, "skipped": skipped}
