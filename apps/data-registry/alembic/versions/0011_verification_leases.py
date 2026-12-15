"""Renewable verification leases and retry scheduling.

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transfers",
        sa.Column("verification_retry_base", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("transfers", sa.Column("verification_retry_after", sa.DateTime(timezone=True)))
    op.add_column(
        "transfers", sa.Column("verification_lease_expires_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("transfers", "verification_lease_expires_at")
    op.drop_column("transfers", "verification_retry_after")
    op.drop_column("transfers", "verification_retry_base")
