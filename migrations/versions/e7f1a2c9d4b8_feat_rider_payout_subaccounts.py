"""Rider payout + Paystack subaccount fields (handover-split migration).

Under the payment-at-handover + dynamic-split model Paystack approved for
Markt's live account, the delivery partner receives their share of the
handover charge directly, via their own Paystack subaccount. Sellers already
have these columns (added in d9e0f1a2b3c4); riders are a separate table
(delivery_users) and had no payout fields at all, so add the mirror set here.

Revision ID: e7f1a2c9d4b8
Revises: f3a9c1d6b240
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "e7f1a2c9d4b8"
down_revision = "f3a9c1d6b240"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    return column in {
        col["name"] for col in inspect(op.get_bind()).get_columns(table)
    }


def upgrade():
    if not _column_exists("delivery_users", "paystack_subaccount_code"):
        op.add_column(
            "delivery_users",
            sa.Column("paystack_subaccount_code", sa.String(length=50), nullable=True),
        )
    if not _column_exists("delivery_users", "payout_bank_code"):
        op.add_column(
            "delivery_users",
            sa.Column("payout_bank_code", sa.String(length=10), nullable=True),
        )
    if not _column_exists("delivery_users", "payout_account_number"):
        op.add_column(
            "delivery_users",
            sa.Column("payout_account_number", sa.String(length=20), nullable=True),
        )
    if not _column_exists("delivery_users", "payout_account_name"):
        op.add_column(
            "delivery_users",
            sa.Column("payout_account_name", sa.String(length=100), nullable=True),
        )


def downgrade():
    op.drop_column("delivery_users", "payout_account_name")
    op.drop_column("delivery_users", "payout_account_number")
    op.drop_column("delivery_users", "payout_bank_code")
    op.drop_column("delivery_users", "paystack_subaccount_code")
