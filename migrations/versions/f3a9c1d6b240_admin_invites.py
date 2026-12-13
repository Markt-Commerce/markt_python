"""Admin invites

A console-driven, audited way to create staff, alternative to the server CLI
(app/admin/invites.py): a super_admin invites an email + role, the invitee
accepts via a single-use token link and sets their own password. Only the
SHA-256 hash of the token is stored.

Revision ID: f3a9c1d6b240
Revises: 6d1f0b3e8a24
Create Date: 2026-12-11
"""

from alembic import op
import sqlalchemy as sa


revision = "f3a9c1d6b240"
down_revision = "6d1f0b3e8a24"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "admin_invites",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=120), nullable=False),
        sa.Column("admin_role", sa.String(length=32), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("invited_by_id", sa.String(length=12), nullable=True),
        sa.Column("accepted_user_id", sa.String(length=12), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("accepted_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["invited_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_admin_invites_email", "admin_invites", ["email"])
    op.create_index(
        "ix_admin_invites_token_hash", "admin_invites", ["token_hash"], unique=True
    )
    op.create_index("ix_admin_invites_status", "admin_invites", ["status"])
    op.create_index(
        "ix_admin_invites_invited_by_id", "admin_invites", ["invited_by_id"]
    )
    op.create_index(
        "ix_admin_invites_email_status", "admin_invites", ["email", "status"]
    )


def downgrade():
    op.drop_index("ix_admin_invites_email_status", table_name="admin_invites")
    op.drop_index("ix_admin_invites_invited_by_id", table_name="admin_invites")
    op.drop_index("ix_admin_invites_status", table_name="admin_invites")
    op.drop_index("ix_admin_invites_token_hash", table_name="admin_invites")
    op.drop_index("ix_admin_invites_email", table_name="admin_invites")
    op.drop_table("admin_invites")
