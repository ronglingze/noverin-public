"""Index active Memory and Wiki records for scoped lexical retrieval."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE VIRTUAL TABLE knowledge_fts USING fts5(
            record_id UNINDEXED, kind UNINDEXED, project_id UNINDEXED,
            title, summary, content, tokenize='trigram'
        )
    """)
    def insert(alias: str, kind: str) -> str:
        return f"""
                INSERT INTO knowledge_fts(record_id,kind,project_id,title,summary,content)
                SELECT {alias}.id,'{kind}',{alias}.project_id,
                    coalesce(json_extract({alias}.data_json,'$.title'),''),
                    coalesce(json_extract({alias}.data_json,'$.summary'),''),
                    coalesce(json_extract({alias}.data_json,'$.content'),'')
            """
    for table, kind in (("memories", "memory"), ("wiki_entries", "wiki")):
        op.execute(insert("r", kind) + f" FROM {table} r WHERE r.status='active'")
        op.execute(f"""
            CREATE TRIGGER {table}_knowledge_insert AFTER INSERT ON {table}
            WHEN new.status='active' BEGIN
                {insert("new", kind)} WHERE new.status='active';
            END
        """)
        op.execute(f"""
            CREATE TRIGGER {table}_knowledge_update AFTER UPDATE ON {table}
            WHEN old.status IS NOT new.status OR old.project_id IS NOT new.project_id
                OR json_extract(old.data_json,'$.title') IS NOT json_extract(new.data_json,'$.title')
                OR json_extract(old.data_json,'$.summary') IS NOT json_extract(new.data_json,'$.summary')
                OR json_extract(old.data_json,'$.content') IS NOT json_extract(new.data_json,'$.content')
            BEGIN
                DELETE FROM knowledge_fts WHERE record_id=old.id AND kind='{kind}';
                {insert("new", kind)} WHERE new.status='active';
            END
        """)
        op.execute(f"""
            CREATE TRIGGER {table}_knowledge_delete AFTER DELETE ON {table} BEGIN
                DELETE FROM knowledge_fts WHERE record_id=old.id AND kind='{kind}';
            END
        """)


def downgrade() -> None:
    for table in ("memories", "wiki_entries"):
        for action in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER {table}_knowledge_{action}")
    op.execute("DROP TABLE knowledge_fts")
