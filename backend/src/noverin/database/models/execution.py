from __future__ import annotations

from sqlalchemy import CheckConstraint, ForeignKey, Index, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..base import Base


class RunModel(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint("status IN ('pending','running','completed','failed','cancelled','interrupted')", name="status"),
        Index("ix_runs_project_created", "project_id", "created_at"),
        Index("ix_runs_conversation_created", "conversation_id", "created_at"),
        Index("uq_runs_active_conversation", "conversation_id", unique=True,
              sqlite_where=text("status IN ('pending', 'running') AND conversation_id IS NOT NULL")),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("conversations.id", ondelete="SET NULL"))
    status: Mapped[str]
    user_message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str]
    started_at: Mapped[str | None]
    updated_at: Mapped[str]
    completed_at: Mapped[str | None]
    error: Mapped[str | None] = mapped_column(Text)
    stop_reason: Mapped[str | None]
    recovered_from_run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    source: Mapped[str | None]
    source_id: Mapped[str | None]
    scheduled_for: Mapped[str | None]
    triggered_at: Mapped[str | None]
    mode: Mapped[str] = mapped_column(server_default="normal")
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    config_json: Mapped[str | None] = mapped_column(Text)
    events: Mapped[list[RunEventModel]] = relationship(back_populates="run", passive_deletes=True)
    checkpoint: Mapped[CheckpointModel | None] = relationship(back_populates="run", passive_deletes=True)


class RunEventModel(Base):
    __tablename__ = "events"
    __table_args__ = (UniqueConstraint("run_id", "sequence"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    sequence: Mapped[int]
    type: Mapped[str]
    event_time: Mapped[str]
    data_json: Mapped[str] = mapped_column(Text)
    run: Mapped[RunModel] = relationship(back_populates="events")


class CheckpointModel(Base):
    __tablename__ = "checkpoints"

    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    sequence: Mapped[int]
    data_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str]
    updated_at: Mapped[str]
    run: Mapped[RunModel] = relationship(back_populates="checkpoint")


class ToolExecutionModel(Base):
    __tablename__ = "tool_executions"
    __table_args__ = (
        CheckConstraint("status IN ('started','succeeded','failed','uncertain')", name="status"),
        Index("uq_tool_executions_idempotency_key", "idempotency_key", unique=True),
    )

    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    step: Mapped[int] = mapped_column(primary_key=True)
    call_id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    status: Mapped[str]
    updated_at: Mapped[str]
    idempotency_key: Mapped[str | None]
    request_hash: Mapped[str | None]
    result_json: Mapped[str | None] = mapped_column(Text)
    recovery_json: Mapped[str | None] = mapped_column(Text)
    reconciled_at: Mapped[str | None]


class AutomationModel(Base):
    __tablename__ = "automations"
    __table_args__ = (Index("ix_automations_due", "status", "next_run_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    data_json: Mapped[str] = mapped_column(Text)
    status: Mapped[str]
    next_run_at: Mapped[str | None]
    updated_at: Mapped[str]
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)


class AutomationOccurrenceModel(Base):
    __tablename__ = "automation_occurrences"
    __table_args__ = (UniqueConstraint("automation_id", "scheduled_for"),)

    trigger_id: Mapped[str] = mapped_column(primary_key=True)
    automation_id: Mapped[str] = mapped_column(ForeignKey("automations.id", ondelete="CASCADE"))
    scheduled_for: Mapped[str]
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), unique=True)
    state: Mapped[str]
    created_at: Mapped[str]


class EvidenceModel(Base):
    __tablename__ = "evidence"
    __table_args__ = (Index("ix_evidence_run_created", "run_id", "created_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    kind: Mapped[str]
    data_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str]
