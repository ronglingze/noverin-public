from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.models.knowledge import DocumentModel
from ..database.models.workspace import ProjectModel
from ..database.session import Database
from ..util import dumps, loads, now


class ProjectService:
    """Persist project identity independently of its workspace path."""

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _view(project: ProjectModel) -> dict[str, Any]:
        return {name: getattr(project, name) for name in ("id", "name", "workspace", "created_at", "updated_at")}

    async def ensure_default(self, workspace: str | Path) -> dict[str, Any]:
        async with self.db.sessions.begin() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            marker = await session.get(DocumentModel, "default_project_id")
            if marker:
                project = await session.get(ProjectModel, loads(marker.value_json, None))
                if project is None:
                    raise RuntimeError("Default project does not exist")
            else:
                root = self.normalize_workspace(workspace)
                projects = await self._all(session)
                project = next((item for item in projects if item.workspace == root), None)
                if project is None:
                    self._check_unique(projects, root)
                    stamp = now()
                    project = ProjectModel(id=str(uuid4()), name="Default Project", workspace=root, created_at=stamp, updated_at=stamp)
                    session.add(project)
                session.add(DocumentModel(key="default_project_id", value_json=dumps(project.id)))
            return self._view(project)

    @staticmethod
    async def _all(session: AsyncSession) -> list[ProjectModel]:
        result = await session.scalars(select(ProjectModel).order_by(ProjectModel.created_at, ProjectModel.id))
        return list(result.all())

    @staticmethod
    def normalize_workspace(value: str | Path) -> str:
        raw = str(value).strip()
        if not raw:
            raise ValueError("Workspace path is required")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise ValueError("Workspace path must be absolute")
        path = path.resolve()
        if not path.is_dir():
            raise ValueError("Workspace must be an existing directory")
        return str(path)

    @staticmethod
    def _name(value: str) -> str:
        result = value.strip()
        if not result or len(result) > 120:
            raise ValueError("Project name must contain 1 to 120 characters")
        return result

    async def list(self) -> list[dict[str, Any]]:
        async with self.db.sessions() as session:
            return [self._view(project) for project in await self._all(session)]

    async def get(self, project_id: str) -> dict[str, Any]:
        async with self.db.sessions() as session:
            project = await session.get(ProjectModel, project_id)
            if project is None:
                raise KeyError("Project not found")
            return self._view(project)

    async def create(self, name: str, workspace: str | Path) -> dict[str, Any]:
        stamp = now()
        project = ProjectModel(
            id=str(uuid4()), name=self._name(name), workspace=self.normalize_workspace(workspace),
            created_at=stamp, updated_at=stamp,
        )
        try:
            async with self.db.sessions.begin() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                self._check_unique(await self._all(session), project.workspace)
                session.add(project)
        except IntegrityError as exc:
            raise ValueError("Workspace is already bound to a project") from exc
        return self._view(project)

    @staticmethod
    def _check_unique(projects: list[ProjectModel], workspace: str, exclude: str | None = None) -> None:
        for project in projects:
            if project.id == exclude:
                continue
            try:
                same = os.path.samefile(workspace, project.workspace)
            except OSError:
                same = workspace == project.workspace
            if same:
                raise ValueError("Workspace is already bound to a project")
            if ProjectService.workspaces_overlap(Path(workspace), Path(project.workspace)):
                raise ValueError("Project workspaces must not overlap")

    @staticmethod
    def workspaces_overlap(first: Path, second: Path) -> bool:
        if first.is_relative_to(second) or second.is_relative_to(first):
            return True
        for path, ancestors in ((first, second.parents), (second, first.parents)):
            for ancestor in ancestors:
                try:
                    if path.samefile(ancestor):
                        return True
                except OSError:
                    continue
        return False

    async def update(self, project_id: str, *, name: str | None = None, workspace: str | Path | None = None) -> dict[str, Any]:
        try:
            async with self.db.sessions.begin() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                project = await session.get(ProjectModel, project_id)
                if project is None:
                    raise KeyError("Project not found")
                if workspace is not None:
                    new_workspace = self.normalize_workspace(workspace)
                    self._check_unique(await self._all(session), new_workspace, exclude=project_id)
                    project.workspace = new_workspace
                if name is not None:
                    project.name = self._name(name)
                project.updated_at = now()
        except IntegrityError as exc:
            raise ValueError("Workspace is already bound to a project") from exc
        return self._view(project)
