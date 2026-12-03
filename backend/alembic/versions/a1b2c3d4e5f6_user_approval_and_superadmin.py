"""user approval gate + superadmin role

New sign-ups land in approval_status='pending' and can't log in until a
superadmin approves them. Existing users are grandfathered to 'approved' via a
server-default, which is then dropped so the app controls new rows. Also widens
the users.role CHECK constraint to allow the new 'superadmin' value.

Revision ID: a1b2c3d4e5f6
Revises: f4a5b6c7d8e9
Create Date: 2026-12-03 03:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'a1b2c3d4e5f6'
down_revision = 'f4a5b6c7d8e9'
branch_labels = None
depends_on = None


_APPROVAL = sa.Enum('pending', 'approved', 'rejected',
                    name='userapprovalstatus', native_enum=False, length=32)

_OLD_ROLES = ('driver', 'provider', 'fleet_manager', 'admin')
_NEW_ROLES = ('driver', 'provider', 'fleet_manager', 'admin', 'superadmin')


def _role_in(values: tuple[str, ...]) -> str:
    inner = ", ".join(f"'{v}'" for v in values)
    return f"role IN ({inner})"


def _drop_role_check() -> None:
    # The non-native Enum CHECK constraint is named after the enum type
    # ('userrole'), but detect it defensively in case it was created under a
    # different name, so this works against any live schema.
    op.execute("""
    DO $$
    DECLARE cname text;
    BEGIN
      SELECT con.conname INTO cname
      FROM pg_constraint con
      JOIN pg_class rel ON rel.oid = con.conrelid
      WHERE rel.relname = 'users'
        AND con.contype = 'c'
        AND pg_get_constraintdef(con.oid) ILIKE '%role%'
      LIMIT 1;
      IF cname IS NOT NULL THEN
        EXECUTE format('ALTER TABLE users DROP CONSTRAINT %I', cname);
      END IF;
    END $$;
    """)


def upgrade() -> None:
    # 1. Approval columns. Grandfather every existing user to 'approved' via a
    #    server-default, then drop the default so new rows are app-controlled.
    op.add_column('users', sa.Column(
        'approval_status', _APPROVAL,
        nullable=False, server_default='approved'))
    op.add_column('users', sa.Column(
        'approved_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('users', sa.Column(
        'approved_by', sa.UUID(as_uuid=True), nullable=True))
    op.create_index('ix_users_approval_status', 'users', ['approval_status'])
    op.create_foreign_key('fk_users_approved_by', 'users', 'users',
                          ['approved_by'], ['id'], ondelete='SET NULL')
    op.alter_column('users', 'approval_status', server_default=None)

    # 2. Widen the role CHECK constraint to include 'superadmin'.
    _drop_role_check()
    op.create_check_constraint('userrole', 'users', _role_in(_NEW_ROLES))


def downgrade() -> None:
    # Narrow the role constraint back (any superadmins would violate it, so map
    # them down to admin first).
    op.execute("UPDATE users SET role = 'admin' WHERE role = 'superadmin'")
    _drop_role_check()
    op.create_check_constraint('userrole', 'users', _role_in(_OLD_ROLES))

    op.drop_constraint('fk_users_approved_by', 'users', type_='foreignkey')
    op.drop_index('ix_users_approval_status', table_name='users')
    op.drop_column('users', 'approved_by')
    op.drop_column('users', 'approved_at')
    op.drop_column('users', 'approval_status')
