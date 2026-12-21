"""Business: OEM dealer flag + brands + dealer group

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-21

OEM truck dealerships (Mack/Volvo, Freightliner, International, Kenworth,
Peterbilt dealer groups) live in the businesses table so they appear in the
finder and on the map. `is_oem_dealer` drives the "OEM parts" facet;
`oem_brands` lists the makes a location carries; `dealer_group` is the group
the branch belongs to.
"""
from alembic import op
import sqlalchemy as sa

revision = "e5f6a7b8c9d0"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "businesses",
        sa.Column("is_oem_dealer", sa.Boolean(), nullable=False,
                  server_default=sa.text("false")),
    )
    op.add_column("businesses", sa.Column("oem_brands", sa.JSON(), nullable=True))
    op.add_column("businesses", sa.Column("dealer_group", sa.String(length=128), nullable=True))
    op.create_index("ix_businesses_is_oem_dealer", "businesses", ["is_oem_dealer"])
    op.alter_column("businesses", "is_oem_dealer", server_default=None)


def downgrade() -> None:
    op.drop_index("ix_businesses_is_oem_dealer", table_name="businesses")
    op.drop_column("businesses", "dealer_group")
    op.drop_column("businesses", "oem_brands")
    op.drop_column("businesses", "is_oem_dealer")
