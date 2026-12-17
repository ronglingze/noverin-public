"""Persist tool invocation identity and bounded replay results."""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tool_executions", sa.Column("idempotency_key", sa.String(), nullable=True))
    op.add_column("tool_executions", sa.Column("request_hash", sa.String(), nullable=True))
    op.add_column("tool_executions", sa.Column("result_json", sa.Text(), nullable=True))
    op.create_index("uq_tool_executions_idempotency_key", "tool_executions", ["idempotency_key"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_tool_executions_idempotency_key", table_name="tool_executions")
    with op.batch_alter_table("tool_executions") as batch:
        batch.drop_column("result_json")
        batch.drop_column("request_hash")
        batch.drop_column("idempotency_key")
