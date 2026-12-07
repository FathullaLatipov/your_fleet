"""Work order: originating Telegram chat (for booking post-back)

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-08

Lets a work order remember the Telegram chat it came from, so the booking
confirmation and shop address can be posted back to that chat.
"""
from alembic import op
import sqlalchemy as sa

revision = "c3d4e5f6a7b8"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("work_orders", sa.Column("tg_chat_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("work_orders", "tg_chat_id")
