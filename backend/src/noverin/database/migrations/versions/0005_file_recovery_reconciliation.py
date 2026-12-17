"""Persist file-operation recovery intents and reconciliation state."""

from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tool_executions", sa.Column("recovery_json", sa.Text(), nullable=True))
    op.add_column("tool_executions", sa.Column("reconciled_at", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("tool_executions") as batch:
        batch.drop_column("reconciled_at")
        batch.drop_column("recovery_json")
