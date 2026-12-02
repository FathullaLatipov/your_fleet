"""pti rich flow: tokens + inspection mode/trailer/location

Revision ID: c1d2e3f4a5b6
Revises: b2d8f3a1c6e9
Create Date: 2026-12-02 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'c1d2e3f4a5b6'
down_revision = 'b2d8f3a1c6e9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'pti_tokens',
        sa.Column('id', sa.UUID(as_uuid=True), nullable=False),
        sa.Column('token', sa.String(length=64), nullable=False),
        sa.Column('owner_user_id', sa.UUID(as_uuid=True), nullable=False),
        sa.Column('chat_id', sa.BigInteger(), nullable=False),
        sa.Column('driver_name', sa.String(length=128), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['owner_user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('token', name='uq_pti_token'),
    )
    op.create_index(op.f('ix_pti_tokens_token'), 'pti_tokens', ['token'])
    op.create_index(op.f('ix_pti_tokens_owner_user_id'), 'pti_tokens', ['owner_user_id'])

    op.add_column('pre_trip_inspections',
                  sa.Column('mode', sa.String(length=8), nullable=False, server_default='photo'))
    op.add_column('pre_trip_inspections',
                  sa.Column('trailer_id', sa.UUID(as_uuid=True), nullable=True))
    op.add_column('pre_trip_inspections',
                  sa.Column('trailer_unit', sa.String(length=32), nullable=True))
    op.add_column('pre_trip_inspections', sa.Column('lat', sa.Float(), nullable=True))
    op.add_column('pre_trip_inspections', sa.Column('lng', sa.Float(), nullable=True))
    op.add_column('pre_trip_inspections',
                  sa.Column('location_label', sa.String(length=128), nullable=True))
    op.create_foreign_key('fk_pti_trailer', 'pre_trip_inspections', 'trailers',
                          ['trailer_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint('fk_pti_trailer', 'pre_trip_inspections', type_='foreignkey')
    op.drop_column('pre_trip_inspections', 'location_label')
    op.drop_column('pre_trip_inspections', 'lng')
    op.drop_column('pre_trip_inspections', 'lat')
    op.drop_column('pre_trip_inspections', 'trailer_unit')
    op.drop_column('pre_trip_inspections', 'trailer_id')
    op.drop_column('pre_trip_inspections', 'mode')
    op.drop_index(op.f('ix_pti_tokens_owner_user_id'), table_name='pti_tokens')
    op.drop_index(op.f('ix_pti_tokens_token'), table_name='pti_tokens')
    op.drop_table('pti_tokens')
