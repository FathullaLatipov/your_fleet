"""Driver AI shop-calling: work_order_calls + quote ranking columns

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-21

Phase 1 of the driver AI shop-calling feature. A `work_order_calls` row records
each AI call to a shop; new `work_order_quotes` columns carry the numeric ETA,
distance, the originating call, and the balanced-scorer rank. Fully reversible.
"""
from alembic import op
import sqlalchemy as sa

revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "work_order_calls",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("work_order_id", sa.UUID(), nullable=False),
        sa.Column("business_id", sa.UUID(), nullable=True),
        sa.Column("phone", sa.String(length=32), nullable=True),
        sa.Column("engine", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_s", sa.Integer(), nullable=True),
        sa.Column("transcript", sa.JSON(), nullable=True),
        sa.Column("outcome", sa.JSON(), nullable=True),
        sa.Column("llm_usd", sa.Float(), nullable=True),
        sa.Column("tts_chars", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["work_order_id"], ["work_orders.id"]),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"]),
    )
    op.create_index("ix_work_order_calls_work_order_id", "work_order_calls",
                    ["work_order_id"])

    op.add_column("work_order_quotes", sa.Column("eta_minutes", sa.Integer(), nullable=True))
    op.add_column("work_order_quotes", sa.Column("distance_mi", sa.Float(), nullable=True))
    op.add_column("work_order_quotes", sa.Column("work_order_call_id", sa.UUID(), nullable=True))
    op.add_column("work_order_quotes", sa.Column("rank", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_work_order_quotes_call", "work_order_quotes", "work_order_calls",
        ["work_order_call_id"], ["id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_work_order_quotes_call", "work_order_quotes",
                       type_="foreignkey")
    op.drop_column("work_order_quotes", "rank")
    op.drop_column("work_order_quotes", "work_order_call_id")
    op.drop_column("work_order_quotes", "distance_mi")
    op.drop_column("work_order_quotes", "eta_minutes")
    op.drop_index("ix_work_order_calls_work_order_id", table_name="work_order_calls")
    op.drop_table("work_order_calls")
