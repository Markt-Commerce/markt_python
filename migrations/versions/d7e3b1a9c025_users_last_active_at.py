"""Add users.last_active_at for re-engagement targeting.

The re-engagement notification layer (docs/REENGAGEMENT_NOTIFICATIONS_SPEC.md)
needs a reliable "last activity" signal to find inactive users. last_login_at
is insufficient -- it only moves on login, and long-lived sessions mean logins
are rare -- so this column is touched (throttled) on meaningful activity:
GET /users/bootstrap and socket connect.

Revision ID: d7e3b1a9c025
Revises: f3a9c1d6b240
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "d7e3b1a9c025"
down_revision = "f3a9c1d6b240"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    return column in {
        col["name"] for col in inspect(op.get_bind()).get_columns(table)
    }


def _index_exists(table: str, name: str) -> bool:
    return name in {ix["name"] for ix in inspect(op.get_bind()).get_indexes(table)}


def upgrade():
    if not _column_exists("users", "last_active_at"):
        op.add_column(
            "users",
            sa.Column("last_active_at", sa.DateTime(), nullable=True),
        )
    if not _index_exists("users", "ix_users_last_active_at"):
        op.create_index("ix_users_last_active_at", "users", ["last_active_at"])


def downgrade():
    if _index_exists("users", "ix_users_last_active_at"):
        op.drop_index("ix_users_last_active_at", table_name="users")
    if _column_exists("users", "last_active_at"):
        op.drop_column("users", "last_active_at")
