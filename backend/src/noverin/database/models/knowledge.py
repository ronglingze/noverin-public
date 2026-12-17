from sqlalchemy import CheckConstraint, ForeignKey, Index, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base


class MemoryModel(Base):
    __tablename__ = "memories"
    __table_args__ = (Index("ix_memories_project_status", "project_id", "status", "updated_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    data_json: Mapped[str] = mapped_column(Text)
    status: Mapped[str]
    updated_at: Mapped[str]
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"))


class WikiEntryModel(Base):
    __tablename__ = "wiki_entries"
    __table_args__ = (Index("ix_wiki_project_status", "project_id", "status", "updated_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    status: Mapped[str]
    data_json: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str]


class SkillModel(Base):
    __tablename__ = "skills"
    __table_args__ = (
        UniqueConstraint("project_id", "name"),
        Index("uq_skills_user_name", "name", unique=True, sqlite_where=text("project_id IS NULL")),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"))
    data_json: Mapped[str] = mapped_column(Text)


class SkillVersionModel(Base):
    __tablename__ = "skill_versions"
    __table_args__ = (UniqueConstraint("name", "scope", "version"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    scope: Mapped[str]
    version: Mapped[int]
    data_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str]


class SkillCandidateModel(Base):
    __tablename__ = "skill_candidates"

    id: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[str]
    data_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str]
    updated_at: Mapped[str]


class McpServerModel(Base):
    __tablename__ = "mcp_servers"

    id: Mapped[str] = mapped_column(primary_key=True)
    data_json: Mapped[str] = mapped_column(Text)


class SettingModel(Base):
    __tablename__ = "settings"
    __table_args__ = (
        CheckConstraint("project_id IS NULL OR conversation_id IS NULL", name="single_scope"),
        Index("uq_settings_project", "project_id", unique=True, sqlite_where=text("project_id IS NOT NULL")),
        Index("uq_settings_conversation", "conversation_id", unique=True, sqlite_where=text("conversation_id IS NOT NULL")),
        Index("uq_settings_application", text("(1)"), unique=True, sqlite_where=text("project_id IS NULL AND conversation_id IS NULL")),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    values_json: Mapped[str] = mapped_column(Text)
    version: Mapped[int]


class DocumentModel(Base):
    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(primary_key=True)
    value_json: Mapped[str] = mapped_column(Text)
