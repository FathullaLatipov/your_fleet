"""Work order: truck location + Gemini triage analysis

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-08

Adds the place the truck is (free text + geocoded point) and a JSON column
holding Gemini's structured read of the description.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "b2c3d4e5f6a7"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("work_orders", sa.Column("location_text", sa.String(length=255), nullable=True))
    op.add_column("work_orders", sa.Column("location_lat", sa.Float(), nullable=True))
    op.add_column("work_orders", sa.Column("location_lng", sa.Float(), nullable=True))
    op.add_column(
        "work_orders",
        sa.Column("ai_analysis", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("work_orders", "ai_analysis")
    op.drop_column("work_orders", "location_lng")
    op.drop_column("work_orders", "location_lat")
    op.drop_column("work_orders", "location_text")
