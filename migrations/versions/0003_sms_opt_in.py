"""Add separate SMS consent to contacts."""

from alembic import op
import sqlalchemy as sa

revision = "0003_sms_opt_in"
down_revision = "0002_email_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "contacts",
        sa.Column("sms_opted_in", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("contacts", "sms_opted_in")
