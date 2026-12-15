"""Register Courier endpoints and grant directory visibility to SSO accounts."""

import sqlalchemy as sa

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "courier_servers",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("url", sa.String(512), nullable=False, unique=True),
    )
    op.create_table(
        "courier_server_users",
        sa.Column(
            "server_id",
            sa.String(64),
            sa.ForeignKey("courier_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    op.create_index("ix_courier_server_users_user_id", "courier_server_users", ["user_id"])


def downgrade() -> None:
    op.drop_table("courier_server_users")
    op.drop_table("courier_servers")
