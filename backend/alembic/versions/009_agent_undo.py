"""Undo markers in the audit log; idempotency keys may wait for their answer.

Revision ID: 009
Revises: 008
Create Date: 2026-12-13
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "009"
down_revision = "008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── 1. audit_log: which entry undid an action, and when ──
    #    An entry that was undone must not be offered for undo again.
    op.add_column("audit_log", sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "audit_log",
        sa.Column(
            "undone_by_entry_id",
            sa.Integer(),
            sa.ForeignKey("audit_log.id", ondelete="SET NULL", name="fk_audit_log_undone_by"),
            nullable=True,
        ),
    )

    # ── 2. idempotency_keys: the key is written with the change, the answer afterwards ──
    #    NULL status: the request was accepted, its answer is not stored yet.
    op.alter_column("idempotency_keys", "response_status", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    # A stored answer is mandatory again; keys still waiting for one are dropped.
    op.execute("DELETE FROM idempotency_keys WHERE response_status IS NULL")
    op.alter_column("idempotency_keys", "response_status", existing_type=sa.Integer(), nullable=False)
    op.drop_constraint("fk_audit_log_undone_by", "audit_log", type_="foreignkey")
    op.drop_column("audit_log", "undone_by_entry_id")
    op.drop_column("audit_log", "undone_at")
