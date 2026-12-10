"""Business: truck-stop flag + amenities

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-11

Imported truck stops (TA/Petro, STM Tires) live in the businesses table so they
appear in the finder and on the map. `is_truck_stop` drives the "Truck stops"
facet; `amenities` holds the amenity keys marked in the source feed.
"""
from alembic import op
import sqlalchemy as sa

revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "businesses",
        sa.Column("is_truck_stop", sa.Boolean(), nullable=False,
                  server_default=sa.text("false")),
    )
    op.add_column("businesses", sa.Column("amenities", sa.JSON(), nullable=True))
    op.create_index(
        "ix_businesses_is_truck_stop", "businesses", ["is_truck_stop"]
    )
    # Drop the server default now that existing rows are backfilled to false;
    # the ORM supplies the value on insert.
    op.alter_column("businesses", "is_truck_stop", server_default=None)


def downgrade() -> None:
    op.drop_index("ix_businesses_is_truck_stop", table_name="businesses")
    op.drop_column("businesses", "amenities")
    op.drop_column("businesses", "is_truck_stop")
