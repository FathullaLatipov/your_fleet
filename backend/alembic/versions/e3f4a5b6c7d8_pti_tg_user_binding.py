"""pti: bind inspections + link tokens to the Telegram user

Lets the bot attach a walk-around video only to an inspection started by the
same Telegram user, so in a group one driver's clip can't land on another
driver's report.

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
Create Date: 2026-12-03 01:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'e3f4a5b6c7d8'
down_revision = 'd2e3f4a5b6c7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('pti_tokens', sa.Column('tg_user_id', sa.BigInteger(), nullable=True))
    op.add_column('pre_trip_inspections', sa.Column('tg_user_id', sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column('pre_trip_inspections', 'tg_user_id')
    op.drop_column('pti_tokens', 'tg_user_id')
