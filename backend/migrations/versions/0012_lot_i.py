"""Store manufacturer warranty observations and rate limits."""

import sqlalchemy as sa
from alembic import op

revision = "0012_lot_i"
down_revision = "0011_email"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("manufacturer_warranty_checks"):
        op.create_table(
            "manufacturer_warranty_checks",
            sa.Column(
                "equipment_id",
                sa.String(36),
                sa.ForeignKey("equipment.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("last_attempt_at", sa.Float, nullable=False),
            sa.Column("provider", sa.String(16)),
            sa.Column("serial", sa.Text),
            sa.Column("result", sa.JSON),
        )
    if not inspector.has_table("manufacturer_warranty_limits"):
        op.create_table(
            "manufacturer_warranty_limits",
            sa.Column("provider", sa.String(16), primary_key=True),
            sa.Column("next_allowed_at", sa.Float, nullable=False),
        )


def downgrade() -> None:
    op.drop_table("manufacturer_warranty_limits")
    op.drop_table("manufacturer_warranty_checks")
