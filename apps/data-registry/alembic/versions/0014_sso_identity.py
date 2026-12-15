"""Store OIDC user links and project access for SSO sessions."""

import sqlalchemy as sa

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("oidc_issuer", sa.String(512)))
    op.add_column("users", sa.Column("oidc_subject", sa.String(255)))
    op.create_unique_constraint("uq_users_oidc_identity", "users", ["oidc_issuer", "oidc_subject"])
    op.add_column("upload_invitations", sa.Column("sso_purpose", sa.String(20)))
    op.create_unique_constraint(
        "uq_invitations_sso_grant", "upload_invitations", ["user_id", "sso_purpose"]
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT 1 FROM users WHERE oidc_issuer IS NOT NULL LIMIT 1")):
        raise RuntimeError("Restore a pre-SSO backup to downgrade identity data")
    op.drop_constraint("uq_invitations_sso_grant", "upload_invitations")
    op.drop_column("upload_invitations", "sso_purpose")
    op.drop_constraint("uq_users_oidc_identity", "users")
    op.drop_column("users", "oidc_subject")
    op.drop_column("users", "oidc_issuer")
