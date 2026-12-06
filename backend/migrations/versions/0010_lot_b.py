"""Persist the production workspace, accounts and login limits."""

import sqlalchemy as sa
from alembic import op

revision = "0010_lot_b"
down_revision = "0009_auth_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("workspace"):
        op.create_table(
            "workspace",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("email_domain", sa.String(253), nullable=False),
            sa.Column("siren", sa.String(9)),
            sa.Column("contact_email", sa.String(254), nullable=False),
            sa.CheckConstraint("id = 1", name="ck_workspace_singleton"),
        )
    if not inspector.has_table("accounts"):
        op.create_table(
            "accounts",
            sa.Column("person_id", sa.String(36), sa.ForeignKey("people.id"), primary_key=True),
            sa.Column("email", sa.String(254), nullable=False, unique=True),
            sa.Column("password_hash", sa.Text(), nullable=False),
            sa.Column("active", sa.Boolean(), nullable=False),
        )
    if not inspector.has_table("login_attempts"):
        op.create_table(
            "login_attempts",
            sa.Column("scope", sa.String(80), primary_key=True),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("expires_at", sa.Integer(), nullable=False),
        )
        op.create_index("ix_login_attempts_expires_at", "login_attempts", ["expires_at"])


def downgrade() -> None:
    op.drop_table("login_attempts")
    op.drop_table("accounts")
    op.drop_table("workspace")
