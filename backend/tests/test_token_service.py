"""Migration 006 and the token service behind agent API tokens."""
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from app.database import Base, engine

NEW_TABLES = {"api_tokens", "audit_log"}


def _table_names(diff) -> set[str]:
    """The tables one compare_metadata entry belongs to.

    An entry is either `(operation, schema_item)` or, for column changes, a
    list of `(operation, schema, table, column, ...)` tuples.
    """
    if isinstance(diff, list):
        return {change[2] for change in diff}
    item = diff[1]
    return {getattr(item, "table", item).name}


def test_migration_006_matches_the_models():
    """Migration 006 creates exactly what the models declare.

    `alembic check` cannot be used as-is: the older migrations already drift
    from the models (user_id columns were added nullable, budgets carries a
    leftover index), so the comparison is limited to the two new tables.
    """
    with engine.connect() as conn:
        assert NEW_TABLES <= set(inspect(conn).get_table_names())
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diffs = compare_metadata(context, Base.metadata)

    assert NEW_TABLES <= set(Base.metadata.tables)
    assert [diff for diff in diffs if _table_names(diff) & NEW_TABLES] == []
