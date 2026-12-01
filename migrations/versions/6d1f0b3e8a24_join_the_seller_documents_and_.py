"""join the seller-documents and business-orders branches

Revision ID: 6d1f0b3e8a24
Revises: a1c7e9d2b4f0, c3e8a51f9d27
Create Date: 2026-11-29

Two branches were cut from different points and merged independently, so the
chain forked:

    e9f4a1b2c3d4 --> a1c7e9d2b4f0  (sellers.verification_documents)
    b7d2e94c1a58 --> c3e8a51f9d27  (orders.is_business + index)

Since #176 merged, develop has had two heads: the lint job's single-head check
fails and the integration job dies on `flask db upgrade head`, on develop and
on every PR cut from it.

Structural only: no schema change, nothing to do in either direction. The two
touch disjoint tables (`sellers` versus `orders`), so their order relative to
each other never mattered.
"""

from alembic import op
import sqlalchemy as sa

revision = "6d1f0b3e8a24"
down_revision = ("a1c7e9d2b4f0", "c3e8a51f9d27")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
