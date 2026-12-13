"""Limits, pause and idempotency keys for self-directed agent tokens.

Revision ID: 008
Revises: 007
Create Date: 2026-12-13
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "008"
down_revision = "007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── 1. api_tokens: a user can pause a token and set limits for its writes ──
    #    NULL limits mean: the defaults from config.py apply.
    op.add_column("api_tokens", sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("api_tokens", sa.Column("limits", sa.JSON(), nullable=True))

    # ── 2. idempotency_keys: the stored answer of a write sent with an Idempotency-Key ──
    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.Integer(), primary_key=True, index=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "api_token_id",
            sa.Integer(),
            sa.ForeignKey("api_tokens.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=False),
        sa.Column("response_body", sa.JSON(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("api_token_id", "key", name="uq_idempotency_keys_token_key"),
    )


def downgrade() -> None:
    op.drop_table("idempotency_keys")
    op.drop_column("api_tokens", "limits")
    op.drop_column("api_tokens", "paused_at")
