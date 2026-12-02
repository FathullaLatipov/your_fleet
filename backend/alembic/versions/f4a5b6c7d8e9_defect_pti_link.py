"""inspection defects: link back to the source PTI inspection

Lets the truck's PTI-defects tab link each defect to the inspection it came
from, so a manager can open the full inspection (photos/video + AI notes).

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
Create Date: 2026-12-03 02:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'f4a5b6c7d8e9'
down_revision = 'e3f4a5b6c7d8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('inspection_defects',
                  sa.Column('pti_id', sa.UUID(as_uuid=True), nullable=True))
    op.create_index('ix_inspection_defects_pti_id', 'inspection_defects', ['pti_id'])
    op.create_foreign_key('fk_inspection_defects_pti_id', 'inspection_defects',
                          'pre_trip_inspections', ['pti_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint('fk_inspection_defects_pti_id', 'inspection_defects', type_='foreignkey')
    op.drop_index('ix_inspection_defects_pti_id', table_name='inspection_defects')
    op.drop_column('inspection_defects', 'pti_id')
