"""The one order in which data rows are locked.

Every transaction that holds a row of one table while it goes for a row of another takes them in this order,
ascending by id within a table — the undo of an agent's request, an agent's write, the user's own category
delete, an account deletion — so none of them can wait for a row another holds while that one waits for a row
it holds: the deadlock the undo review found (the undo: transactions, then rules; a rule update with its apply:
the rule, then the transactions) came of two orders.

    api_tokens  (first lock of an agent's request and of an undo: agent_writes.lock_token, undo_service.lock_tokens)
      → transactions → rules → budgets → import_jobs → csv_presets → categories

import_jobs has that place because a transaction is inserted with its import job (a restored imported row takes
the key-share lock on the job after the undo locked its transactions) and because the clear-history's DELETE on
the jobs sets the job's transactions to no job: both take transactions, then import_jobs, and nothing takes
them the other way round.

What counts as a lock: an explicit `SELECT … FOR UPDATE` (`lock_rows`), the lock an UPDATE or DELETE takes, the
key-share lock the database takes on a referenced row when a rule, a budget or a transaction is inserted
with its category or its import job — the category comes last for that reason too —, and a referential action:
the SET NULL that `ON DELETE SET NULL` performs on the referencing rows locks them while the DELETE holds the
referenced row (the clear-history's DELETE on import_jobs touches the job's transactions, so it locks those
first).

The rule for a path that will write rows of several tables: before its first write, lock through `lock_rows`
every row it may change, table by table in this order — the whole set the apply of a rule may recategorize,
the transactions, rules and budget a category delete reaches — then write. Rows it only reads are not locked;
rows it inserts are new (nothing to lock). An import only inserts, and a write of one row
(`transactions.py`, `rules.py` delete, budgets, presets) locks that one row.

Who locks what, in order:
- undo_service.lock_rows: the update and create rows of the units, per table in LOCK_ORDER.
- rule_service.lock_apply_targets (every apply, and a rule create or update before it touches the rule): the
  transactions the apply may change.
- transaction_service.bulk_categorize: the transactions of the request.
- category_service.lock_tree (every category delete): the category's transactions, rules and budget, then the
  category.
- import_service.delete_all (the clear-history): the transactions of the user's jobs, before the DELETE on the
  jobs and its SET NULL on them.
- auth_service.delete_account: the same order for the whole account, the tokens first.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Budget, Category, CSVPreset, ImportJob, Rule, Transaction

LOCK_ORDER = (Transaction, Rule, Budget, ImportJob, CSVPreset, Category)


def lock_rows(db: Session, model, *criteria, ids: Iterable[int] | None = None, load: bool = False) -> None:
    """`SELECT … FOR UPDATE` on the rows of `model` that match `criteria` — and whose id is in `ids` — one statement,
    ascending by id: the rows are locked in that order, and a second lock of a row the transaction holds is free.

    `load` hands the rows themselves back and refreshes what the session holds of them (the undo judges its rows
    as they were locked; a category delete gets its category as it was locked); by default only the ids are
    selected, and the identity map is left alone.
    """
    where = list(criteria)
    if ids is not None:
        where.append(model.id.in_(sorted(set(ids))))
    if not where:
        return
    statement = select(model if load else model.id).where(*where).order_by(model.id).with_for_update()
    if load:
        statement = statement.execution_options(populate_existing=True)
    db.execute(statement)
