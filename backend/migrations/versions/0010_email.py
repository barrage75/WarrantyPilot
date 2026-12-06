"""Store mailbox configuration with encrypted credentials."""

import sqlalchemy as sa
from alembic import op

revision = "0010_email"
down_revision = "0009_auth_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("mail_settings"):
        op.create_table(
            "mail_settings",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("config", sa.JSON, nullable=False),
        )


def downgrade() -> None:
    op.drop_table("mail_settings")
