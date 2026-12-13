"""Make user_id NOT NULL on all entity tables.

Revision ID: 007
Revises: 006
Create Date: 2026-12-13
"""

from alembic import op
import sqlalchemy as sa

revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None

TABLES = ("categories", "transactions", "rules", "import_jobs", "csv_presets", "budgets")


def upgrade() -> None:
    # ── 1. Assign rows without an owner, but only when the owner is unambiguous ──
    #    A deployment that predates multi-user support may still hold such rows.
    #    With exactly one user they belong to that user; otherwise nobody can
    #    tell, so stop before anything changes and let the operator decide.
    bind = op.get_bind()
    users = bind.execute(sa.text("SELECT count(*) FROM users")).scalar_one()
    owner = bind.execute(sa.text("SELECT id FROM users")).scalar() if users == 1 else None
    for table in TABLES:
        orphans = bind.execute(sa.text(f"SELECT count(*) FROM {table} WHERE user_id IS NULL")).scalar_one()
        if not orphans:
            continue
        if owner is None:
            raise RuntimeError(
                f"Cannot migrate: {orphans} rows in {table} have no owner and "
                f"there are {users} users; assign them first."
            )
        op.execute(sa.text(f"UPDATE {table} SET user_id = :owner WHERE user_id IS NULL").bindparams(owner=owner))

    # ── 2. Tighten the columns ────────────────────────────────────────────────
    for table in TABLES:
        op.alter_column(table, "user_id", nullable=False, existing_type=sa.Integer())


def downgrade() -> None:
    for table in TABLES:
        op.alter_column(table, "user_id", nullable=True, existing_type=sa.Integer())
