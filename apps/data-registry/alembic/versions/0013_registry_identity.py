"""Add public project identities and bound invitation profiles.

Revision ID: 0013
Revises: 0012
"""

import hashlib

import sqlalchemy as sa

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("public_id", sa.String(16)))
    op.add_column("projects", sa.Column("short_name", sa.String(80)))
    projects = sa.table(
        "projects",
        sa.column("id", sa.Uuid()),
        sa.column("project_code", sa.String(6)),
        sa.column("public_id", sa.String(16)),
        sa.column("short_name", sa.String(80)),
    )
    connection = op.get_bind()
    allocated = set()
    for identity, code in connection.execute(
        sa.select(projects.c.id, projects.c.project_code).order_by(projects.c.id)
    ).all():
        public_id = (identity.bytes[:6] + identity.bytes[-2:]).hex()
        attempt = 0
        while public_id in allocated:
            attempt += 1
            public_id = hashlib.sha256(identity.bytes + attempt.to_bytes(8, "big")).hexdigest()[:16]
        allocated.add(public_id)
        connection.execute(
            projects.update()
            .where(projects.c.id == identity)
            .values(public_id=public_id, short_name=code)
        )
    op.alter_column("projects", "public_id", nullable=False)
    op.alter_column("projects", "short_name", nullable=False)
    op.create_unique_constraint("uq_projects_public_id", "projects", ["public_id"])
    op.alter_column("users", "email", existing_type=sa.String(320), nullable=True)
    op.add_column("upload_invitations", sa.Column("user_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_invitation_user_id", "upload_invitations", "users", ["user_id"], ["id"]
    )
    op.create_index("ix_upload_invitations_user_id", "upload_invitations", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_upload_invitations_user_id", table_name="upload_invitations")
    op.drop_constraint("fk_invitation_user_id", "upload_invitations", type_="foreignkey")
    op.drop_column("upload_invitations", "user_id")
    users = sa.table("users", sa.column("id", sa.Uuid()), sa.column("email", sa.String(320)))
    connection = op.get_bind()
    for identity in connection.scalars(sa.select(users.c.id).where(users.c.email.is_(None))):
        connection.execute(
            users.update().where(users.c.id == identity).values(email=f"{identity}@courier.invalid")
        )
    op.alter_column("users", "email", existing_type=sa.String(320), nullable=False)
    op.drop_constraint("uq_projects_public_id", "projects", type_="unique")
    op.drop_column("projects", "short_name")
    op.drop_column("projects", "public_id")
