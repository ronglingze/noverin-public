from __future__ import annotations

import hashlib
import mimetypes
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..api.protocol import RpcFault
from ..util import now, uid


class ArtifactService:
    def __init__(self, settings, workflow, projects, run_workspaces, get_run, broadcast):
        self.settings = settings
        self.workflow = workflow
        self.projects = projects
        self.run_workspaces = run_workspaces
        self.run_get = get_run
        self.broadcast = broadcast


    async def publish_artifact(self, *, path: Path, title: str, description: str | None, run_id: str) -> dict[str, Any]:
        path = path.resolve()
        run = (await self.run_get({"run_id": run_id}))["run"]
        workspace = self.run_workspaces.get(run_id)
        if workspace is None:
            project = await self.projects.get(run["project_id"])
            workspace = Path(project["workspace"]).resolve()
        path.relative_to(workspace)
        if not path.is_file():
            raise FileNotFoundError(path)
        if path.stat().st_size > 100 * 1024 * 1024:
            raise ValueError("Artifact exceeds the 100 MiB limit")
        aid, stamp = uid(), now()
        managed = self.settings.data_dir / "artifacts" / aid / path.name
        managed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, managed)
        data = managed.read_bytes()
        artifact = {
            "id": aid,
            "kind": "file",
            "title": title,
            "description": description,
            "filename": path.name,
            "mime_type": mimetypes.guess_type(path.name)[0],
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "run_id": run_id,
            "conversation_id": run["conversation_id"],
            "task_id": None,
            "source_url": None,
            "created_at": stamp,
            "storage_path": str(managed),
        }
        await self.workflow.create_artifact(artifact)
        public = {k: v for k, v in artifact.items() if k != "storage_path"}
        await self.broadcast("artifact.created", public)
        return public

    async def publish_url_artifact(self, *, url: str, title: str, description: str | None, run_id: str) -> dict[str, Any]:

        parsed = urlsplit(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Artifact URL must use http or https")
        aid, stamp = uid(), now()
        run = (await self.run_get({"run_id": run_id}))["run"]
        artifact = {
            "id": aid,
            "kind": "url",
            "title": title.strip() or url,
            "description": description,
            "filename": None,
            "mime_type": None,
            "size_bytes": 0,
            "sha256": None,
            "run_id": run_id,
            "conversation_id": run["conversation_id"],
            "task_id": None,
            "source_url": url.strip(),
            "created_at": stamp,
            "storage_path": None,
        }
        await self.workflow.create_artifact(artifact)
        public = {key: value for key, value in artifact.items() if key != "storage_path"}
        await self.broadcast("artifact.created", public)
        return public

    async def artifact_list(self, params: dict[str, Any]) -> dict[str, Any]:
        items = await self.workflow.artifacts(
            project_id=params.get("project_id"), conversation_id=params.get("conversation_id"),
            run_id=params.get("run_id"), limit=max(1, min(int(params.get("limit", 50)), 500)),
        )
        return {"artifacts": [{k: v for k, v in item.items() if k != "storage_path"} for item in items]}

    async def artifact_get(self, params: dict[str, Any]) -> dict[str, Any]:
        aid = str(params.get("id") or params.get("artifact_id") or "")
        item = await self.workflow.artifact(aid)
        if item is None:
            raise RpcFault(-32000, "Artifact not found")
        return {"artifact": {k: v for k, v in item.items() if k != "storage_path"}}

    async def artifact_path(self, aid: str) -> Path | None:
        item = await self.workflow.artifact(aid)
        storage_path = item.get("storage_path") if item else None
        if not storage_path:
            return None
        path = Path(storage_path).resolve()
        try:
            path.relative_to((self.settings.data_dir / "artifacts").resolve())
        except ValueError:
            return None
        return path if path.is_file() else None
