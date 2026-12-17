"""Initial Noverin business schema and message search."""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE kv (
	"key" VARCHAR NOT NULL,
	value_json TEXT NOT NULL,
	CONSTRAINT pk_kv PRIMARY KEY ("key")
)
    """)
    op.execute("""
CREATE TABLE mcp_servers (
	id VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	CONSTRAINT pk_mcp_servers PRIMARY KEY (id)
)
    """)
    op.execute("""
CREATE TABLE permission_rules (
	id VARCHAR NOT NULL,
	tool_name VARCHAR NOT NULL,
	effect VARCHAR NOT NULL,
	scope VARCHAR NOT NULL,
	scope_id VARCHAR NOT NULL,
	matcher_json TEXT NOT NULL,
	description VARCHAR NOT NULL,
	created_at VARCHAR NOT NULL,
	CONSTRAINT pk_permission_rules PRIMARY KEY (id)
)
    """)
    op.execute("""
CREATE TABLE projects (
	id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	workspace VARCHAR NOT NULL,
	created_at VARCHAR NOT NULL,
	updated_at VARCHAR NOT NULL,
	CONSTRAINT pk_projects PRIMARY KEY (id),
	CONSTRAINT uq_projects_workspace UNIQUE (workspace)
)
    """)
    op.execute("""
CREATE TABLE skill_candidates (
	id VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	created_at VARCHAR NOT NULL,
	updated_at VARCHAR NOT NULL,
	CONSTRAINT pk_skill_candidates PRIMARY KEY (id)
)
    """)
    op.execute("""
CREATE TABLE skill_versions (
	id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	scope VARCHAR NOT NULL,
	version INTEGER NOT NULL,
	data_json TEXT NOT NULL,
	created_at VARCHAR NOT NULL,
	CONSTRAINT pk_skill_versions PRIMARY KEY (id),
	CONSTRAINT uq_skill_versions_name UNIQUE (name, scope, version)
)
    """)
    op.execute("""
CREATE TABLE tasks (
	id VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	updated_at VARCHAR NOT NULL,
	CONSTRAINT pk_tasks PRIMARY KEY (id)
)
    """)
    op.execute("""
CREATE TABLE automations (
	id VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	status VARCHAR NOT NULL,
	next_run_at VARCHAR,
	updated_at VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	CONSTRAINT pk_automations PRIMARY KEY (id),
	CONSTRAINT fk_automations_project_id_projects FOREIGN KEY(project_id) REFERENCES projects (id)
)
    """)
    op.execute("""
CREATE INDEX ix_automations_due ON automations (status, next_run_at)
    """)
    op.execute("""
CREATE INDEX ix_automations_project_id ON automations (project_id)
    """)
    op.execute("""
CREATE TABLE conversations (
	id VARCHAR NOT NULL,
	title VARCHAR NOT NULL,
	created_at VARCHAR NOT NULL,
	updated_at VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	CONSTRAINT pk_conversations PRIMARY KEY (id),
	CONSTRAINT fk_conversations_project_id_projects FOREIGN KEY(project_id) REFERENCES projects (id)
)
    """)
    op.execute("""
CREATE INDEX ix_conversations_project_id ON conversations (project_id)
    """)
    op.execute("""
CREATE TABLE memories (
	id VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	status VARCHAR NOT NULL,
	updated_at VARCHAR NOT NULL,
	project_id VARCHAR,
	CONSTRAINT pk_memories PRIMARY KEY (id),
	CONSTRAINT fk_memories_project_id_projects FOREIGN KEY(project_id) REFERENCES projects (id)
)
    """)
    op.execute("""
CREATE INDEX ix_memories_project_status ON memories (project_id, status, updated_at)
    """)
    op.execute("""
CREATE TABLE skills (
	id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	project_id VARCHAR,
	data_json TEXT NOT NULL,
	CONSTRAINT pk_skills PRIMARY KEY (id),
	CONSTRAINT uq_skills_project_id UNIQUE (project_id, name),
	CONSTRAINT fk_skills_project_id_projects FOREIGN KEY(project_id) REFERENCES projects (id)
)
    """)
    op.execute("""
CREATE UNIQUE INDEX uq_skills_user_name ON skills (name) WHERE project_id IS NULL
    """)
    op.execute("""
CREATE TABLE wiki_entries (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	updated_at VARCHAR NOT NULL,
	CONSTRAINT pk_wiki_entries PRIMARY KEY (id),
	CONSTRAINT fk_wiki_entries_project_id_projects FOREIGN KEY(project_id) REFERENCES projects (id)
)
    """)
    op.execute("""
CREATE INDEX ix_wiki_project_status ON wiki_entries (project_id, status, updated_at)
    """)
    op.execute("""
CREATE TABLE conversation_context_boundaries (
	conversation_id VARCHAR NOT NULL,
	last_message_id INTEGER NOT NULL,
	CONSTRAINT pk_conversation_context_boundaries PRIMARY KEY (conversation_id),
	CONSTRAINT fk_conversation_context_boundaries_conversation_id_conversations FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE TABLE messages (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	conversation_id VARCHAR NOT NULL,
	role VARCHAR NOT NULL,
	content TEXT,
	name VARCHAR,
	tool_call_id VARCHAR,
	tool_calls_json TEXT,
	reasoning TEXT,
	created_at VARCHAR NOT NULL,
	CONSTRAINT fk_messages_conversation_id_conversations FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE INDEX ix_messages_conversation_id_id ON messages (conversation_id, id)
    """)
    op.execute("""
CREATE TABLE runs (
	id VARCHAR NOT NULL,
	conversation_id VARCHAR,
	status VARCHAR NOT NULL,
	user_message TEXT NOT NULL,
	created_at VARCHAR NOT NULL,
	started_at VARCHAR,
	updated_at VARCHAR NOT NULL,
	completed_at VARCHAR,
	error TEXT,
	stop_reason VARCHAR,
	recovered_from_run_id VARCHAR,
	source VARCHAR,
	source_id VARCHAR,
	scheduled_for VARCHAR,
	triggered_at VARCHAR,
	mode VARCHAR DEFAULT 'normal' NOT NULL,
	project_id VARCHAR NOT NULL,
	config_json TEXT,
	CONSTRAINT pk_runs PRIMARY KEY (id),
	CONSTRAINT ck_runs_status CHECK (status IN ('pending','running','completed','failed','cancelled','interrupted')),
	CONSTRAINT fk_runs_conversation_id_conversations FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE SET NULL,
	CONSTRAINT fk_runs_recovered_from_run_id_runs FOREIGN KEY(recovered_from_run_id) REFERENCES runs (id) ON DELETE SET NULL,
	CONSTRAINT fk_runs_project_id_projects FOREIGN KEY(project_id) REFERENCES projects (id)
)
    """)
    op.execute("""
CREATE INDEX ix_runs_conversation_created ON runs (conversation_id, created_at)
    """)
    op.execute("""
CREATE INDEX ix_runs_project_created ON runs (project_id, created_at)
    """)
    op.execute("""
CREATE UNIQUE INDEX uq_runs_active_conversation ON runs (conversation_id) WHERE status IN ('pending', 'running') AND conversation_id IS NOT NULL
    """)
    op.execute("""
CREATE TABLE approvals (
	id VARCHAR NOT NULL,
	run_id VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	status VARCHAR NOT NULL,
	created_at VARCHAR NOT NULL,
	CONSTRAINT pk_approvals PRIMARY KEY (id),
	CONSTRAINT fk_approvals_run_id_runs FOREIGN KEY(run_id) REFERENCES runs (id) ON DELETE CASCADE
)
    """)
    op.create_index("ix_approvals_run_created", "approvals", ["run_id", "created_at"])
    op.execute("""
CREATE TABLE artifacts (
	id VARCHAR NOT NULL,
	run_id VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	created_at VARCHAR NOT NULL,
	CONSTRAINT pk_artifacts PRIMARY KEY (id),
	CONSTRAINT fk_artifacts_run_id_runs FOREIGN KEY(run_id) REFERENCES runs (id) ON DELETE CASCADE
)
    """)
    op.create_index("ix_artifacts_run_created", "artifacts", ["run_id", "created_at"])
    op.execute("""
CREATE TABLE settings (
	id VARCHAR NOT NULL,
	project_id VARCHAR,
	conversation_id VARCHAR,
	values_json TEXT NOT NULL,
	version INTEGER NOT NULL,
	CONSTRAINT pk_settings PRIMARY KEY (id),
	CONSTRAINT ck_settings_single_scope CHECK (project_id IS NULL OR conversation_id IS NULL),
	CONSTRAINT fk_settings_project_id_projects FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE,
	CONSTRAINT fk_settings_conversation_id_conversations FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE UNIQUE INDEX uq_settings_application ON settings ((1)) WHERE project_id IS NULL AND conversation_id IS NULL
    """)
    op.execute("""
CREATE UNIQUE INDEX uq_settings_conversation ON settings (conversation_id) WHERE conversation_id IS NOT NULL
    """)
    op.execute("""
CREATE UNIQUE INDEX uq_settings_project ON settings (project_id) WHERE project_id IS NOT NULL
    """)
    op.execute("""
CREATE TABLE automation_occurrences (
	trigger_id VARCHAR NOT NULL,
	automation_id VARCHAR NOT NULL,
	scheduled_for VARCHAR NOT NULL,
	run_id VARCHAR NOT NULL,
	state VARCHAR NOT NULL,
	created_at VARCHAR NOT NULL,
	CONSTRAINT pk_automation_occurrences PRIMARY KEY (trigger_id),
	CONSTRAINT uq_automation_occurrences_automation_id UNIQUE (automation_id, scheduled_for),
	CONSTRAINT fk_automation_occurrences_automation_id_automations FOREIGN KEY(automation_id) REFERENCES automations (id) ON DELETE CASCADE,
	CONSTRAINT uq_automation_occurrences_run_id UNIQUE (run_id),
	CONSTRAINT fk_automation_occurrences_run_id_runs FOREIGN KEY(run_id) REFERENCES runs (id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE TABLE checkpoints (
	run_id VARCHAR NOT NULL,
	sequence INTEGER NOT NULL,
	data_json TEXT NOT NULL,
	created_at VARCHAR NOT NULL,
	updated_at VARCHAR NOT NULL,
	CONSTRAINT pk_checkpoints PRIMARY KEY (run_id),
	CONSTRAINT fk_checkpoints_run_id_runs FOREIGN KEY(run_id) REFERENCES runs (id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE TABLE events (
	id VARCHAR NOT NULL,
	run_id VARCHAR NOT NULL,
	sequence INTEGER NOT NULL,
	type VARCHAR NOT NULL,
	event_time VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	CONSTRAINT pk_events PRIMARY KEY (id),
	CONSTRAINT uq_events_run_id UNIQUE (run_id, sequence),
	CONSTRAINT fk_events_run_id_runs FOREIGN KEY(run_id) REFERENCES runs (id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE TABLE evidence (
	id VARCHAR NOT NULL,
	run_id VARCHAR NOT NULL,
	kind VARCHAR NOT NULL,
	data_json TEXT NOT NULL,
	created_at VARCHAR NOT NULL,
	CONSTRAINT pk_evidence PRIMARY KEY (id),
	CONSTRAINT fk_evidence_run_id_runs FOREIGN KEY(run_id) REFERENCES runs (id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE INDEX ix_evidence_run_created ON evidence (run_id, created_at)
    """)
    op.execute("""
CREATE TABLE tool_executions (
	run_id VARCHAR NOT NULL,
	step INTEGER NOT NULL,
	call_id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	updated_at VARCHAR NOT NULL,
	CONSTRAINT pk_tool_executions PRIMARY KEY (run_id, step, call_id),
	CONSTRAINT ck_tool_executions_status CHECK (status IN ('started','succeeded','failed','uncertain')),
	CONSTRAINT fk_tool_executions_run_id_runs FOREIGN KEY(run_id) REFERENCES runs (id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE VIRTUAL TABLE messages_fts USING fts5(
 content, content='messages', content_rowid='id', tokenize='trigram'
)
    """)
    op.execute("""
CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages BEGIN
 INSERT INTO messages_fts(rowid,content) VALUES(new.id,new.content);
END
    """)
    op.execute("""
CREATE TRIGGER messages_fts_delete AFTER DELETE ON messages BEGIN
 INSERT INTO messages_fts(messages_fts,rowid,content) VALUES('delete',old.id,old.content);
END
    """)
    op.execute("""
CREATE TRIGGER messages_fts_update AFTER UPDATE OF content ON messages BEGIN
 INSERT INTO messages_fts(messages_fts,rowid,content) VALUES('delete',old.id,old.content);
 INSERT INTO messages_fts(rowid,content) VALUES(new.id,new.content);
END
    """)


def downgrade() -> None:
    op.execute("DROP TABLE messages_fts")
    op.drop_table("tool_executions")
    op.drop_table("evidence")
    op.drop_table("events")
    op.drop_table("checkpoints")
    op.drop_table("automation_occurrences")
    op.drop_table("settings")
    op.drop_table("artifacts")
    op.drop_table("approvals")
    op.drop_table("runs")
    op.drop_table("messages")
    op.drop_table("conversation_context_boundaries")
    op.drop_table("wiki_entries")
    op.drop_table("skills")
    op.drop_table("memories")
    op.drop_table("conversations")
    op.drop_table("automations")
    op.drop_table("tasks")
    op.drop_table("skill_versions")
    op.drop_table("skill_candidates")
    op.drop_table("projects")
    op.drop_table("permission_rules")
    op.drop_table("mcp_servers")
    op.drop_table("kv")
