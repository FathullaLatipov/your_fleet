"""Driver AI shop-calling Phase 2: itemized quote + call recording columns

Revision ID: d1e2f3a4b5c6
Revises: f6a7b8c9d0e1
Create Date: 2026-12-22

Phase 2 (real voice calls). Additive & reversible:
- work_order_quotes.breakdown    — the fully itemized quote (JSON)
- work_order_calls.recording_path/voice/language/stt_usd — recorded-call metadata
- work_orders.tg_quotes_msg_id   — Telegram message id for the progressive shortlist
"""
from alembic import op
import sqlalchemy as sa

revision = "d1e2f3a4b5c6"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("work_order_quotes", sa.Column("breakdown", sa.JSON(), nullable=True))
    op.add_column("work_order_calls", sa.Column("recording_path", sa.String(length=255), nullable=True))
    op.add_column("work_order_calls", sa.Column("voice", sa.String(length=64), nullable=True))
    op.add_column("work_order_calls", sa.Column("language", sa.String(length=8), nullable=True))
    op.add_column("work_order_calls", sa.Column("stt_usd", sa.Float(), nullable=True))
    op.add_column("work_orders", sa.Column("tg_quotes_msg_id", sa.BigInteger(), nullable=True))
    # One quote per AI call — blocks a duplicate/concurrent result callback from
    # inserting a second quote for the same call. Manual quotes (NULL) exempt.
    op.create_index("uq_quote_call", "work_order_quotes", ["work_order_call_id"],
                    unique=True, postgresql_where=sa.text("work_order_call_id IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("uq_quote_call", table_name="work_order_quotes")
    op.drop_column("work_orders", "tg_quotes_msg_id")
    op.drop_column("work_order_calls", "stt_usd")
    op.drop_column("work_order_calls", "language")
    op.drop_column("work_order_calls", "voice")
    op.drop_column("work_order_calls", "recording_path")
    op.drop_column("work_order_quotes", "breakdown")
