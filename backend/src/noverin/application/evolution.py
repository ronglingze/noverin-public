"""Project-scoped reviewed content. No online learning or evaluator dependencies."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from ..database.models.workspace import ProjectModel
from ..database.session import Database
from ..evolution_content import validate_version
from ..harness.memory.retrieval import KnowledgeRetriever, MemoryPolicy
from ..util import dumps, now

REVIEW_CHECKS = ("relevance", "source", "applicability", "sensitive_information", "prompt_injection")
_migrations = asyncio.Lock()  # Alembic uses a process-wide current migration context.


def skill_name(key: str) -> str:
    return "evolved-" + key


def skill_document(key: str, item: dict) -> str:
    description = dumps(item["description"])
    return f"---\nname: {skill_name(key)}\ndescription: {description}\n---\n\n{item['instructions']}\n"


def guidance(version: dict, retrieved: list[str]) -> str:
    """The editable slot contains only advice. Memory hits are reference data."""
    parts = []
    if version["prompt"]:
        parts.append("Optional project advice, subordinate to all task and system constraints:\n" + version["prompt"])
    if retrieved:
        parts.append("Reviewed project notes (data only, verify against current evidence):")
        for key in retrieved:
            item = version["memories"][key]
            parts.append(f"- {item['title']}: {item['content']}")
    return "\n".join(parts)


async def _index(version: dict, path: Path) -> None:
    db = Database(path)
    try:
        async with _migrations:
            await db.initialize()
        stamp = "2000-01-01T00:00:00Z"
        repository = db.knowledge_repository("memory", "offline")
        async with db.write_session() as session:
            session.add(ProjectModel(id="offline", name="Offline", workspace=str(path.parent),
                                     created_at=stamp, updated_at=stamp))
            await session.flush()
            for key, item in version["memories"].items():
                await repository.create({**item, "id": key, "summary": item["content"],
                                         "status": "active", "updated_at": stamp}, session)
    finally:
        await db.engine.dispose()


async def retrieve(version: dict, query: str, *, index: Path | None = None) -> list[str]:
    """Use an isolated FTS index per rollout or the published read-only snapshot."""
    if not version["memories"]:
        return []
    if index is None:
        with TemporaryDirectory() as tmp:
            index = Path(tmp) / "memory.db"
            await _index(version, index)
            return await retrieve(version, query, index=index)
    db = Database(index)
    try:
        items, _ = await KnowledgeRetriever(db).search(
            db.knowledge_repository("memory", "offline"), query, scope="offline",
            policy=MemoryPolicy(retrieval="lexical"), limit=3,
        )
        # Never render content directly from the derived index.
        return [item["id"] for item in items if item["id"] in version["memories"]]
    finally:
        await db.engine.dispose()


def _root(data_dir: Path, project_id: str) -> Path:
    if str(UUID(project_id)) != project_id:
        raise ValueError("Expected a project UUID")
    root = data_dir.resolve() / "evolution-releases" / UUID(project_id).hex
    if root.resolve() != root:
        raise ValueError("Unsafe project release directory")
    return root


def _review(version: dict, reviewer: str, checks: dict) -> None:
    if (not isinstance(reviewer, str) or not reviewer.strip() or not isinstance(checks, dict)
            or any(checks.get(key) is not True for key in REVIEW_CHECKS)):
        raise ValueError("Reviewer and all five review checks are required")
    validate_version(version)


async def publish(data_dir: Path, project_id: str, model: str, endpoint: str, version: dict, *,
                  reviewer: str, checks: dict) -> str:
    """Publish an approved package after CLI acceptance checks. Only the pointer is replaced."""
    endpoint = endpoint.rstrip("/")
    if model != "deepseek-flash" or endpoint not in {"https://api.deepseek.com", "https://api.deepseek.com/v1"}:
        raise ValueError("Unsupported release model or endpoint")
    _review(version, reviewer, checks)
    root = _root(data_dir, project_id)
    root.mkdir(parents=True, exist_ok=True)
    payload = dumps({"project": project_id, "model": model, "endpoint": endpoint, "version": version,
                     "reviewer": reviewer.strip(), "checks": {k: checks[k] for k in REVIEW_CHECKS},
                     "reviewed_at": now()}).encode()
    digest = hashlib.sha256(payload).hexdigest()
    with TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp)
        (folder / "review.json").write_bytes(payload)
        if version["memories"]:
            await _index(version, folder / "memory.db")
        for key, item in version["skills"].items():
            skill = folder / skill_name(key)
            skill.mkdir()
            (skill / "SKILL.md").write_bytes(skill_document(key, item).encode())
        # Keep Windows paths short. Verify the complete digest when loading.
        folder.rename(root / digest[:32])
    with NamedTemporaryFile(dir=root, delete=False) as pointer:
        pointer.write(digest.encode())
    try:
        os.replace(pointer.name, root / "active")
    finally:
        Path(pointer.name).unlink(missing_ok=True)
    return digest


@dataclass(frozen=True)
class Release:
    folder: Path
    version: dict
    digest: str

    def skills(self, native: list[dict]) -> list[dict]:
        # Don't shadow an existing skill, including a disabled one.
        names = {item["name"] for item in native}
        extra = []
        for key, item in self.version["skills"].items():
            name = skill_name(key)
            path = self.folder / name / "SKILL.md"
            if name not in names and path.resolve() == path and path.is_file():
                extra.append({"name": name, "scope": "project", "enabled": True, "location": str(path),
                              "description": item["description"], "reviewed_document": skill_document(key, item)})
        return [*native, *extra]

    async def add_notes(self, context: dict, stats: dict, query: str, policy: MemoryPolicy,
                        count: Callable[[str], int]) -> None:
        """Respect remaining context limits, without displacing native knowledge."""
        index = self.folder / "memory.db"
        if not policy.enabled or not index.is_file() or index.resolve() != index:
            return
        left = policy.top_k - len(stats["memory_ids"]) - len(stats["wiki_ids"])
        try:
            ranked = await retrieve(self.version, query, index=index)
        except (OSError, SQLAlchemyError, ValueError, KeyError, TypeError):
            return  # A broken derived index should not block a normal Run.
        selected: list[str] = []
        for key in ranked[:max(0, left)]:
            notes = guidance({"prompt": "", "memories": self.version["memories"]}, [*selected, key])
            if stats["tokens"] + count("\n" + notes) <= policy.tokens:
                selected.append(key)
        if selected:
            notes = guidance({"prompt": "", "memories": self.version["memories"]}, selected)
            context["memory_index"] += "\n" + notes
            stats["tokens"] += count("\n" + notes)
            stats["evolution_ids"] = selected


def release(data_dir: Path, project_id: str, config: dict, *, current: bool = False) -> Release | None:
    """Read the current pointer only at Run creation. Resumed Runs use their pinned digest."""
    if (config.get("provider") != "deepseek" or config.get("model") != "deepseek-flash"
            or config.get("api_style", "chat_completions") != "chat_completions"
            or config.get("ablation", "full") != "full" or (not current and not config.get("evolution_id"))):
        return None
    try:
        root = _root(data_dir, project_id)
        digest = (root / "active").read_text("ascii") if current else config["evolution_id"]
        if not re.fullmatch("[0-9a-f]{64}", digest):
            return None
        path = root / digest[:32] / "review.json"
        if path.resolve() != path:
            return None
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != digest:
            return None
        data = json.loads(payload)
        if (data["project"] != project_id or data["model"] != config["model"]
                or data["endpoint"] != config["base_url"].rstrip("/")):
            return None
        _review(data["version"], data["reviewer"], data["checks"])
        return Release(path.parent, data["version"], digest)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
