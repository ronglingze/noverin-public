from sqlalchemy import ForeignKey, Index, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base


class TaskModel(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(primary_key=True)
    data_json: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str]


class ApprovalModel(Base):
    __tablename__ = "approvals"
    __table_args__ = (Index("ix_approvals_run_created", "run_id", "created_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    data_json: Mapped[str] = mapped_column(Text)
    status: Mapped[str]
    created_at: Mapped[str]


class ArtifactModel(Base):
    __tablename__ = "artifacts"
    __table_args__ = (Index("ix_artifacts_run_created", "run_id", "created_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    data_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str]


class PermissionRuleModel(Base):
    __tablename__ = "permission_rules"

    id: Mapped[str] = mapped_column(primary_key=True)
    tool_name: Mapped[str]
    effect: Mapped[str]
    scope: Mapped[str]
    scope_id: Mapped[str]
    matcher_json: Mapped[str] = mapped_column(Text)
    description: Mapped[str]
    created_at: Mapped[str]
