"""pti: walk-around video path

Revision ID: d2e3f4a5b6c7
Revises: c1d2e3f4a5b6
Create Date: 2026-12-03 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'd2e3f4a5b6c7'
down_revision = 'c1d2e3f4a5b6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('pre_trip_inspections',
                  sa.Column('video_path', sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column('pre_trip_inspections', 'video_path')
