from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ...harness.memory.wiki import scan_knowledge
from ...api.protocol import RpcFault, required
from ...config import Settings
from ...database.repositories.extensions import ExtensionRepository
from ...database.session import Database
from ...util import now
from ..projects import ProjectService
from .mcp_settings import McpSettings
from .skill_learning import SkillLearningService


class ExtensionService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        projects: ProjectService,
        skill_learning: SkillLearningService,
        *,
        get_project: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        default_project_id: Callable[[], str | None],
    ) -> None:
        self.settings = settings
        self.db = db
        self.projects = projects
        self.skill_learning = skill_learning
        self._project = get_project
        self._default_project_id = default_project_id
        self.repository = ExtensionRepository(db)
        self.mcp = McpSettings(settings, self.repository)
        self.skill_lock = asyncio.Lock()
        self.skill_learning_lock = asyncio.Lock()

    async def _project_candidate(self, candidate_id: str, project_id: str) -> dict[str, Any]:
        candidate = await self.skill_learning.get(candidate_id)
        if (candidate.get("project_id") or self._default_project_id()) != project_id:
            raise KeyError("Skill candidate not found")
        return candidate

    async def skill_candidate_review(self, params: dict[str, Any]) -> dict[str, Any]:
        async with self.skill_learning_lock:
            project_id = (await self._project(params))["id"]
            candidate_id = str(required(params, "candidate_id"))
            await self._project_candidate(candidate_id, project_id)
            return {"candidate": await self.skill_learning.review(
                candidate_id, reviewer="local_user", checks=dict(required(params, "checks")),
            )}

    async def skill_candidate_quarantine(self, params: dict[str, Any]) -> dict[str, Any]:
        async with self.skill_learning_lock, self.skill_lock:
            project_id = (await self._project(params))["id"]
            candidate_id = str(required(params, "candidate_id"))
            await self._project_candidate(candidate_id, project_id)
            candidate = await self.skill_learning.quarantine(candidate_id, reason=str(required(params, "reason")))
            if candidate.get("promoted_skill"):
                skills = await self.repository.skills()
                for skill in skills:
                    if skill.get("candidate_id") == candidate_id:
                        skill["enabled"] = False
                        await self.repository.save_skill(skill)
            return {"candidate": candidate}

    def _skill_root(self, workspace: Path | None = None) -> Path:
        if workspace is None:
            return self.settings.user_skills_dir.resolve()
        root = workspace / ".noverin" / "skills"
        if root.is_symlink() or root.parent.is_symlink() or not root.resolve().is_relative_to(workspace):
            raise RpcFault(-32602, "Project skill directory escapes the workspace")
        return root

    @staticmethod
    def _skill_path(root: Path, name: str) -> Path:
        if Path(name).name != name or name in {"", ".", ".."}:
            raise RpcFault(-32602, "Invalid skill name")
        folder = root / name
        path = folder / "SKILL.md"
        if folder.is_symlink() or path.is_symlink():
            raise RpcFault(-32602, "Skill paths may not contain symlinks")
        return path

    async def skills_for_project(self, project_id: str, workspace: Path | None = None) -> list[dict[str, Any]]:
        project = await self.projects.get(project_id)
        workspace = (workspace or Path(project["workspace"])).resolve()
        saved = await self.repository.skills()
        available = []
        for scope, root in (("project", self._skill_root(workspace)), ("user", self._skill_root())):
            records = {
                item["name"]: item for item in saved
                if item["scope"] == scope and (scope == "user" or item.get("project_id") == project_id)
            }
            names = set(records)
            if root.is_dir():
                names.update(folder.name for folder in root.iterdir() if folder.is_dir() and not folder.is_symlink())
            for name in sorted(names):
                try:
                    path = self._skill_path(root, name)
                    if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
                        continue
                    metadata, _ = self._parse_skill_document(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, RpcFault):
                    continue
                item = {
                    "name": name, "scope": scope, "enabled": True, "discovered": name not in records,
                    **records.get(name, {}), "location": str(path),
                    "description": metadata.get("description", records.get(name, {}).get("description", "")),
                }
                if scope == "project":
                    item["project_id"] = project_id
                item["resources"] = [
                    {"path": child.relative_to(path.parent).as_posix(), "size_bytes": child.stat().st_size}
                    for child in path.parent.rglob("*") if child.is_file() and not child.is_symlink()
                ][:100]
                available.append(item)
        return available

    @staticmethod
    def _skill_matches(item: dict[str, Any], name: str, scope: str, project_id: str) -> bool:
        return item["name"] == name and item["scope"] == scope and (scope == "user" or item.get("project_id") == project_id)

    async def extension_list(self, params: dict[str, Any]) -> dict[str, Any]:
        mcp = await self.mcp._mcp()
        project = await self._project(params)
        skills = await self.skills_for_project(project["id"])
        diagnostics = []
        for skill in skills:
            location = Path(str(skill.get("location") or ""))
            if not location.is_file():
                diagnostics.append({"name": skill.get("name"), "scope": skill.get("scope"), "error": "SKILL.md is missing"})
                continue
            try:
                content = location.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                diagnostics.append({"name": skill.get("name"), "scope": skill.get("scope"), "error": str(exc)})
                continue
            metadata, instructions = self._parse_skill_document(content)
            if not instructions.strip() or (metadata.get("name") and metadata["name"] != skill.get("name")):
                diagnostics.append(
                    {
                        "name": skill.get("name"),
                        "scope": skill.get("scope"),
                        "error": "Skill metadata is inconsistent or instructions are empty",
                    }
                )
        return {
            "skills": skills,
            "skill_candidates": await self.skill_learning.list(project_id=project["id"]),
            "skill_diagnostics": diagnostics,
            "mcp": {
                "config_path": str(self.settings.database),
                "error": None,
                "restart_required": mcp["servers"] != self.mcp.mcp_configs,
                "servers": [self.mcp._mcp_view(item, workspace=Path(project["workspace"])) for item in mcp["servers"]],
            },
        }

    async def extension_import_preview(self, params: dict[str, Any]) -> dict[str, Any]:
        raw = str(required(params, "input"))
        scope = str(params.get("skill_scope", "project"))
        project = await self._project(params)
        plan = self._extension_plan(raw, scope, project["id"])
        return {"plan": {key: value for key, value in plan.items() if key != "mcp_configs"}}

    async def extension_import_apply(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("confirmed") is not True:
            raise RpcFault(-32602, "confirmed must be true")
        raw = str(required(params, "input"))
        scope = str(params.get("skill_scope", "project"))
        project = await self._project(params)
        plan = self._extension_plan(raw, scope, project["id"])
        expected = plan["fingerprint"]
        if params.get("fingerprint") != expected:
            raise RpcFault(-32001, "Import plan changed")
        if plan.get("mcp_configs"):
            permission = params.get("mcp_permission", "human_approval")
            installed = await self.mcp._add_mcp_servers([
                {**config, "permission": permission} for config in plan["mcp_configs"]
            ])
            return {"skills": [], "mcp_servers": installed, "restart_required": bool(installed)}

        checkout: Path | None = None
        temporary_root: Path | None = None
        try:
            source = plan["source_path"]
            if plan["requires_download"]:
                temporary_root = Path(tempfile.mkdtemp(prefix="noverin-import-", dir=self.settings.data_dir))
                checkout = temporary_root / "repository"
                process = await asyncio.create_subprocess_exec(
                    "git",
                    "clone",
                    "--depth",
                    "1",
                    source,
                    str(checkout),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=120)
                if process.returncode != 0:
                    raise RpcFault(-32002, "Extension download failed", {"details": (stdout + stderr).decode(errors="replace")[-2000:]})
            else:
                checkout = Path(source).expanduser().resolve()
            skill_files = self._discover_skill_files(checkout)
            if not skill_files:
                raise RpcFault(-32602, "No SKILL.md was found in the extension source")
            imported = []
            for skill_file in skill_files:
                imported.append(await self._install_skill_tree(skill_file, scope, raw, project["id"]))
            return {
                "skills": [{"name": item["name"], "scope": item["scope"], "source": raw} for item in imported],
                "mcp_servers": [],
                "restart_required": False,
            }
        finally:
            if temporary_root:
                shutil.rmtree(temporary_root, ignore_errors=True)

    def _extension_plan(self, raw: str, scope: str, project_id: str) -> dict[str, Any]:
        normalized = raw.strip()
        fingerprint = hashlib.sha256(f"{project_id}\n{scope}\n{normalized}".encode()).hexdigest()
        try:
            payload = json.loads(normalized)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("mcpServers"), dict):
            configs = []
            items = []
            for name, value in payload["mcpServers"].items():
                if not isinstance(value, dict) or not value.get("command"):
                    continue
                config = self.mcp._mcp_config({
                    "name": str(name),
                    "command": str(value["command"]),
                    "args": value.get("args") or [],
                    "cwd": value.get("cwd"),
                    "env": value.get("env") or {},
                    "enabled": True,
                    "sandbox": value.get("sandbox") or {"filesystem": "workspace", "network": "denied"},
                })
                configs.append(config)
                items.append({"kind": "mcp", "name": str(name), "source": "inline JSON", "summary": config["command"]})
            if not configs:
                raise RpcFault(-32602, "mcpServers does not contain a valid server")
            return {
                "fingerprint": fingerprint,
                "items": items,
                "actions": [f"Add MCP server {item['name']}" for item in items],
                "warnings": ["MCP commands will start only after Host restart."],
                "requires_download": False,
                "requires_restart": True,
                "mcp_configs": configs,
            }

        source = re.sub(r"^npx\s+skills\s+add\s+", "", normalized, flags=re.I).strip().strip("\"'")
        github = re.fullmatch(r"(?:https://github\.com/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", source)
        requires_download = github is not None
        if github:
            source_path = f"https://github.com/{github.group(1)}/{github.group(2)}.git"
            display_name = github.group(2)
        else:
            local = Path(source).expanduser()
            if not local.exists():
                raise RpcFault(-32602, "Extension input must be a GitHub repository, local path, or mcpServers JSON")
            source_path = str(local.resolve())
            display_name = local.stem or local.name
        return {
            "fingerprint": fingerprint,
            "items": [{"kind": "skill", "name": display_name, "source": source, "summary": "Scan and install SKILL.md files", "scope": scope}],
            "actions": [f"Scan source and install discovered Skills into {scope} scope"],
            "warnings": [],
            "requires_download": requires_download,
            "requires_restart": False,
            "source_path": source_path,
            "mcp_configs": [],
        }

    @staticmethod
    def _discover_skill_files(root: Path) -> list[Path]:
        if root.is_file():
            return [root] if root.name.lower() == "skill.md" and not root.is_symlink() and root.stat().st_size <= 2 * 1024 * 1024 else []
        results = []
        for candidate in root.rglob("SKILL.md"):
            relative = candidate.relative_to(root)
            if any(part in {".git", "node_modules", ".venv", "dist", "build"} for part in relative.parts):
                continue
            if candidate.is_symlink() or candidate.stat().st_size > 2 * 1024 * 1024:
                continue
            results.append(candidate)
        return sorted(results)[:100]

    async def _install_skill_tree(self, skill_file: Path, scope: str, source: str, project_id: str) -> dict[str, Any]:
        content = skill_file.read_text(encoding="utf-8")
        metadata, instructions = self._parse_skill_document(content)
        name = str(metadata.get("name") or skill_file.parent.name).lower().replace("_", "-")
        name = re.sub(r"[^a-z0-9-]", "-", name).strip("-")[:64]
        if not name:
            raise RpcFault(-32602, f"Invalid Skill name in {skill_file}")
        description = str(metadata.get("description") or f"Imported from {source}")
        async with self.skill_lock:
            result = await self._install_skill({
                "name": name, "description": description, "instructions": instructions, "scope": scope, "project_id": project_id,
            }, source_file=skill_file)
        return result["skill"]

    @classmethod
    def _copy_skill_resource(cls, source: Path, target: Path, *, root: Path) -> None:
        if source.is_symlink() or target.is_symlink():
            raise RpcFault(-32602, f"Skill resources may not contain symlinks: {source.name}")
        resolved = source.resolve()
        if source.is_dir() and target.resolve().is_relative_to(resolved):
            raise RpcFault(-32602, "Skill resource contains the destination directory")
        try:
            resolved.relative_to(root.resolve())
        except ValueError as exc:
            raise RpcFault(-32602, "Skill resource escapes its package") from exc
        if source.is_file():
            if source.stat().st_size > 20 * 1024 * 1024:
                raise RpcFault(-32602, f"Skill resource is too large: {source.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            return
        if source.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            for child in source.iterdir():
                if child.name in {".git", "node_modules", ".venv", "dist", "build"}:
                    continue
                cls._copy_skill_resource(child, target / child.name, root=root)

    @staticmethod
    def _parse_skill_document(content: str) -> tuple[dict[str, str], str]:
        if not content.startswith("---\n"):
            return {}, content
        end = content.find("\n---", 4)
        if end < 0:
            return {}, content
        metadata = {}
        for line in content[4:end].splitlines():
            key, separator, value = line.partition(":")
            if separator:
                metadata[key.strip()] = value.strip().strip("\"'")
        return metadata, content[end + 4 :].lstrip()

    async def skill_install(self, params: dict[str, Any]) -> dict[str, Any]:
        async with self.skill_learning_lock, self.skill_lock:
            return await self._install_skill(params)

    async def _install_skill(
        self, params: dict[str, Any], *, source_file: Path | None = None, restored_candidate_id: str | None = None,
    ) -> dict[str, Any]:
        project = await self._project(params)
        project_id = project["id"]
        candidate_id = params.get("candidate_id")
        candidate = None
        if candidate_id:
            try:
                candidate = await self._project_candidate(str(candidate_id), project_id)
            except KeyError as exc:
                raise RpcFault(-32000, "Skill candidate not found") from exc
            if candidate.get("status") != "approved":
                raise RpcFault(-32001, "Skill candidate requires human review")
            if any(scan_knowledge("\n".join(str(candidate.get(key) or "") for key in (
                "title", "description", "instructions", "applicability",
            ))).values()):
                raise RpcFault(-32001, "Unsafe Skill candidate cannot be installed")
            action = candidate.get("action", {})
            target_name = action.get("skill_name") if action.get("kind") == "update" else candidate.get("name")
            if str(params.get("name") or "") != str(target_name or ""):
                raise RpcFault(-32602, "Candidate target changed after review")
            for key in ("description", "instructions"):
                if str(params.get(key) or "") != str(candidate.get(key) or ""):
                    raise RpcFault(-32602, "Candidate content changed after review")
        name = str(required(params, "name")).strip()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 64:
            raise RpcFault(-32602, "Invalid skill name")
        scope = str(params.get("scope", "project"))
        if scope not in {"project", "user"}:
            raise RpcFault(-32602, "Skill scope must be project or user")
        description = str(params.get("description", ""))
        instructions = str(required(params, "instructions"))
        if any(scan_knowledge("\n".join((name, description, instructions))).values()):
            raise RpcFault(-32602, "Skill contains a secret or instruction pattern")
        workspace = Path(project["workspace"]) if scope == "project" else None
        if workspace is not None:
            ProjectService.normalize_workspace(workspace)
            if workspace.resolve() != workspace:
                raise RpcFault(-32602, "Project workspace has moved; update the project path")
        root = self._skill_root(workspace)
        path = self._skill_path(root, name)
        root.mkdir(parents=True, exist_ok=True)
        version_scope = f"project:{project_id}" if scope == "project" else scope
        saved = await self.repository.skills()
        current = next((item for item in saved if self._skill_matches(item, name, scope, project_id)), None)
        doc_exists = path.is_file()
        latest = await self.repository.latest_skill_version(name, version_scope)
        prior_version = int((current or {}).get("version", 1)) if current or doc_exists else 0
        version = max(latest, prior_version) + 1
        item = {
            "name": name, "description": description, "scope": scope, "location": str(path),
            "enabled": True, "candidate_id": str(candidate_id) if candidate_id else restored_candidate_id, "version": version,
        }
        if scope == "project":
            item["project_id"] = project_id
        folder = path.parent
        with tempfile.TemporaryDirectory(prefix=".install-", dir=root) as staging_dir:
            staging = Path(staging_dir)
            new_folder, backup = staging / "new", staging / "previous"
            if folder.is_dir():
                shutil.copytree(folder, new_folder, symlinks=True)
            else:
                new_folder.mkdir()
            if source_file:
                for child in source_file.parent.iterdir():
                    if child != source_file and child.name not in {".git", "node_modules", ".venv"}:
                        self._copy_skill_resource(child, new_folder / child.name, root=source_file.parent)
            (new_folder / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n\n{instructions}\n",
                encoding="utf-8",
            )
            installed = False
            try:
                async with self.db.write_transaction() as db:
                    if doc_exists:
                        metadata, previous = self._parse_skill_document(path.read_text(encoding="utf-8"))
                        await self.repository.add_skill_version(name, version_scope, {
                            "name": name, "scope": scope, "version": prior_version,
                            "description": metadata.get("description", ""), "instructions": previous,
                            "candidate_id": (current or {}).get("candidate_id"),
                        }, now(), db, if_missing=True)
                    await self.repository.add_skill_version(name, version_scope, {
                        "name": name, "scope": scope, "version": version, "description": description,
                        "instructions": instructions, "candidate_id": item["candidate_id"],
                    }, now(), db)
                    await self.repository.save_skill(item, db)
                    if candidate:
                        candidate.update(status="promoted", promoted_skill=name, updated_at=now())
                        await self.repository.promote_candidate(candidate, db)
                    if folder.exists():
                        folder.rename(backup)
                    new_folder.rename(folder)
                    installed = True
            except BaseException:
                if installed:
                    folder.rename(new_folder)
                if backup.exists():
                    backup.rename(folder)
                raise
        return {"skill": item}

    async def skill_history(self, params: dict[str, Any]) -> dict[str, Any]:
        name, scope = str(required(params, "name")), str(required(params, "scope"))
        if scope not in {"project", "user"}:
            raise RpcFault(-32602, "Skill scope must be project or user")
        project_id = (await self._project(params))["id"]
        version_scope = f"project:{project_id}" if scope == "project" else scope
        return {"versions": await self.repository.skill_versions(name, version_scope)}

    async def skill_restore(self, params: dict[str, Any]) -> dict[str, Any]:
        name, scope, version = str(required(params, "name")), str(required(params, "scope")), int(required(params, "version"))
        if scope not in {"project", "user"}:
            raise RpcFault(-32602, "Skill scope must be project or user")
        project_id = (await self._project(params))["id"]
        version_scope = f"project:{project_id}" if scope == "project" else scope
        versions = await self.repository.skill_versions(name, version_scope, version)
        if not versions:
            raise RpcFault(-32000, "Skill version not found")
        saved = versions[0]
        async with self.skill_learning_lock, self.skill_lock:
            candidate_id = saved.get("candidate_id")
            if candidate_id:
                candidate = await self.skill_learning.get(str(candidate_id))
                if candidate.get("status") == "quarantined":
                    raise RpcFault(-32001, "Quarantined Skill version cannot be restored")
            return await self._install_skill({
                "name": name, "scope": scope, "project_id": project_id,
                "description": saved["description"], "instructions": saved["instructions"],
            }, restored_candidate_id=candidate_id)

    async def skill_set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        async with self.skill_lock:
            project_id = (await self._project(params))["id"]
            name, scope = str(required(params, "name")), str(required(params, "scope"))
            item = next((item for item in await self.skills_for_project(project_id)
                         if self._skill_matches(item, name, scope, project_id)), None)
            if not item:
                raise RpcFault(-32000, "Skill not found")
            if params.get("enabled") and item.get("candidate_id"):
                candidate = await self.skill_learning.get(str(item["candidate_id"]))
                if candidate.get("status") == "quarantined":
                    raise RpcFault(-32001, "Quarantined Skill cannot be enabled")
            item["enabled"] = bool(params.get("enabled"))
            await self.repository.save_skill(item)
            return {"skill": item}

    async def skill_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        async with self.skill_lock:
            project_id = (await self._project(params))["id"]
            name, scope = str(required(params, "name")), str(required(params, "scope"))
            selected = next((item for item in await self.skills_for_project(project_id)
                             if self._skill_matches(item, name, scope, project_id)), None)
            if not selected:
                raise RpcFault(-32000, "Skill not found")
            shutil.rmtree(Path(selected["location"]).parent)
            await self.repository.delete_skill(selected)
            return {"deleted": True}
