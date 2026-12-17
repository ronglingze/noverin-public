"""Keep only action metadata in approval history."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE approvals
        SET data_json = json_set(
            data_json,
            '$.arguments', json(
                CASE
                    WHEN json_extract(data_json, '$.tool_name') IN ('write', 'edit', 'write_file', 'edit_file')
                        AND json_type(data_json, '$.arguments.path') = 'text'
                    THEN json_object('path', json_extract(data_json, '$.arguments.path'))
                    ELSE '{}'
                END
            ),
            '$.arguments_redacted', json('true')
        )
        WHERE json_type(data_json, '$.arguments') = 'object'
    """)


def downgrade() -> None:
    # Redacted approval payloads cannot be reconstructed.
    pass
