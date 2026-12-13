"""The Alembic migrations and the ORM models must describe the same schema."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from conftest import TABLES, engine

BACKEND = Path(__file__).resolve().parents[1]

# Tables whose user_id column migration 005 added as nullable.
ENTITY_TABLES = ("categories", "transactions", "rules", "import_jobs", "csv_presets", "budgets")


def _alembic_config() -> Config:
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    return cfg


def _truncate_everything() -> None:
    """Empty every table of the harness's list that exists at the current revision."""
    with engine.begin() as conn:
        existing = set(sa.inspect(conn).get_table_names())
        present = [table for table in TABLES if table in existing]
        conn.execute(text(f"TRUNCATE TABLE {', '.join(present)} RESTART IDENTITY CASCADE"))


def _nullable_user_id_columns(conn) -> set[str]:
    """Tables whose user_id column still accepts NULL."""
    rows = conn.execute(
        text(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'user_id' AND is_nullable = 'YES'"
        )
    )
    return set(rows.scalars())


@pytest.fixture
def at_revision_006(schema):
    """Run the test against the schema as it was before migration 007.

    The harness truncates after every test but expects the schema at head, so
    the teardown empties the tables (orphan rows would make 007 stop again)
    and upgrades back to head in a finally block.
    """
    _truncate_everything()
    command.downgrade(_alembic_config(), "006")
    with engine.connect() as conn:
        assert _nullable_user_id_columns(conn) == set(ENTITY_TABLES)
    try:
        yield
    finally:
        _truncate_everything()
        command.upgrade(_alembic_config(), "head")


def test_alembic_check_reports_no_drift():
    # conftest pins DATABASE_URL to the disposable test database, so the real
    # `alembic check` compares the migrated test schema against the models.
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
        cwd=BACKEND,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_migration_007_backfills_orphan_rows_for_a_single_user(at_revision_006):
    # Raw SQL: the ORM refuses rows without an owner.
    with engine.begin() as conn:
        owner = conn.execute(
            text("INSERT INTO users (email, password_hash, is_active) VALUES ('solo@example.com', 'x', true) RETURNING id")
        ).scalar_one()
        category_id = conn.execute(
            text(
                "INSERT INTO categories (name, color, is_income, is_default, user_id) "
                "VALUES ('Orphan category', '#000000', false, false, NULL) RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            text("INSERT INTO budgets (category_id, amount, user_id) VALUES (:category_id, 10.00, NULL)"),
            {"category_id": category_id},
        )
        conn.execute(
            text(
                "INSERT INTO rules (name, pattern, match_type, category_id, is_active, priority, user_id) "
                "VALUES ('Orphan rule', 'pattern', 'substring', :category_id, true, 0, NULL)"
            ),
            {"category_id": category_id},
        )
        conn.execute(
            text(
                "INSERT INTO transactions (date, amount, description, status, user_id) "
                "VALUES ('2026-01-01', 1.00, 'Orphan transaction', 'uncategorized', NULL)"
            )
        )
        conn.execute(
            text("INSERT INTO csv_presets (name, profile, is_default, user_id) VALUES ('Orphan preset', CAST(:profile AS json), false, NULL)"),
            {"profile": "{}"},
        )
        conn.execute(
            text("INSERT INTO import_jobs (filename, status, processed_rows, duplicate_rows, user_id) VALUES ('orphan.csv', 'pending', 0, 0, NULL)")
        )
        for table in ENTITY_TABLES:
            assert conn.execute(text(f"SELECT count(*) FROM {table} WHERE user_id IS NULL")).scalar_one() == 1

    command.upgrade(_alembic_config(), "007")

    with engine.connect() as conn:
        for table in ENTITY_TABLES:
            assert conn.execute(text(f"SELECT DISTINCT user_id FROM {table}")).scalars().all() == [owner]
        assert _nullable_user_id_columns(conn) == set()


def test_migration_007_stops_when_orphans_have_no_unique_owner(at_revision_006):
    with engine.begin() as conn:
        for email in ("one@example.com", "two@example.com"):
            conn.execute(
                text("INSERT INTO users (email, password_hash, is_active) VALUES (:email, 'x', true)"),
                {"email": email},
            )
        conn.execute(
            text(
                "INSERT INTO transactions (date, amount, description, status, user_id) "
                "VALUES ('2026-01-01', 1.00, 'Orphan transaction', 'uncategorized', NULL)"
            )
        )

    with pytest.raises(RuntimeError) as excinfo:
        command.upgrade(_alembic_config(), "007")

    assert str(excinfo.value) == (
        "Cannot migrate: 1 rows in transactions have no owner and there are 2 users; assign them first."
    )

    # Nothing was touched: the row is still unowned, no column was altered
    # and the schema is still at 006.
    with engine.connect() as conn:
        assert conn.execute(text("SELECT user_id FROM transactions")).scalars().all() == [None]
        assert _nullable_user_id_columns(conn) == set(ENTITY_TABLES)
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "006"


def test_migration_008_round_trip():
    """Downgrade to 007 removes pause, limits and the idempotency keys; head restores them."""
    _truncate_everything()
    command.downgrade(_alembic_config(), "007")
    try:
        with engine.connect() as conn:
            inspector = sa.inspect(conn)
            token_columns = {column["name"]: column for column in inspector.get_columns("api_tokens")}
            assert "limits" not in token_columns and "paused_at" not in token_columns
            assert "idempotency_keys" not in inspector.get_table_names()
    finally:
        _truncate_everything()
        command.upgrade(_alembic_config(), "head")

    with engine.connect() as conn:
        inspector = sa.inspect(conn)
        token_columns = {column["name"]: column for column in inspector.get_columns("api_tokens")}
        assert token_columns["limits"]["nullable"] and token_columns["paused_at"]["nullable"]
        unique = {name for constraint in inspector.get_unique_constraints("idempotency_keys") for name in constraint["column_names"]}
        assert unique == {"api_token_id", "key"}
        foreign_keys = {(fk["referred_table"], fk["options"].get("ondelete")) for fk in inspector.get_foreign_keys("idempotency_keys")}
        assert foreign_keys == {("users", "CASCADE"), ("api_tokens", "CASCADE")}


def test_migration_009_round_trip():
    """Downgrade to 008 drops the undo markers and demands a stored status; head restores both."""
    _truncate_everything()
    command.downgrade(_alembic_config(), "008")
    try:
        with engine.connect() as conn:
            inspector = sa.inspect(conn)
            audit_columns = {column["name"]: column for column in inspector.get_columns("audit_log")}
            assert "undone_at" not in audit_columns and "undone_by_entry_id" not in audit_columns
            status = {column["name"]: column for column in inspector.get_columns("idempotency_keys")}
            assert status["response_status"]["nullable"] is False
    finally:
        _truncate_everything()
        command.upgrade(_alembic_config(), "head")

    with engine.connect() as conn:
        inspector = sa.inspect(conn)
        audit_columns = {column["name"]: column for column in inspector.get_columns("audit_log")}
        assert audit_columns["undone_at"]["nullable"] and audit_columns["undone_by_entry_id"]["nullable"]
        self_reference = [fk for fk in inspector.get_foreign_keys("audit_log") if fk["referred_table"] == "audit_log"]
        assert {tuple(fk["constrained_columns"]) for fk in self_reference} == {("undone_by_entry_id",)}
        assert self_reference[0]["options"]["ondelete"] == "SET NULL"
        status = {column["name"]: column for column in inspector.get_columns("idempotency_keys")}
        assert status["response_status"]["nullable"] is True
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "009"
