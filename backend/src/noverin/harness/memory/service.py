from __future__ import annotations

import builtins
import json
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from .storage import KnowledgeStorage
from ...util import dumps, now, uid
from .wiki import scan_knowledge

ReflectionModel = Callable[[str], Awaitable[str]]


def _core_key(key: str) -> str:
    return key.strip().lower().replace(" ", "_")[:80]


def is_observation_tool(name: str) -> bool:
    """Historical retrieval and bookkeeping are not independent new evidence."""
    return bool(name) and not name.startswith((
        "memory_", "wiki_", "core_memory_", "history_", "session_", "evidence_", "skill_",
        "task_", "automation_",
    )) and name not in {"tool_search", "time_now", "execute_code"}


class MemoryService:
    """管理长期记忆的候选、人工审核、版本修订和归档。"""

    def __init__(self, db: KnowledgeStorage, *, max_active: int = 50, project_id: str | None = None):
        self.db = db
        self.max_active = max_active
        self.project_id = project_id
        self.repository = db.knowledge_repository("memory", self.storage_project_id)

    def _key(self, key: str) -> str:
        return f"{key}:{self.project_id}" if self.project_id else key

    @property
    def storage_project_id(self) -> str | None:
        return None if self.project_id == "user" else self.project_id

    async def list(self) -> dict[str, Any]:
        items = await self.repository.list()
        active = [item for item in items if item.get("status") == "active"]
        archived = [item for item in items if item.get("status") == "archived"]
        candidates = [item for item in items if item.get("status") == "candidate"]
        quarantined = [item for item in items if item.get("status") == "quarantined"]
        superseded = [item for item in items if item.get("status") == "superseded"]
        return {
            "core": await self.render_core(),
            "core_entries": await self.core_entries_detailed(),
            "active": active,
            "archived": archived,
            "candidates": candidates,
            "quarantined": quarantined,
            "superseded": superseded,
            "active_count": len(active),
            "max_active": self.max_active,
            "maintenance": await self.db.get_json(self._key("memory_maintenance_state"), {"last_run_at": None, "archived": 0}),
        }

    async def create(
        self, *, title: str, summary: str, content: str, reason: str = "agent_tool",
        source_ref: str | None = None, applicability: str = "user", supersedes_id: str | None = None,
        core_key: str | None = None, source_type: str = "manual",
        memory_kind: str = "semantic", source_events: builtins.list[dict] | None = None,
        source_run_ids: builtins.list[str] | None = None,
        source_user_run_ids: builtins.list[str] | None = None, session: Any = None,
    ) -> dict[str, Any]:
        # 新记忆先作为候选保存；是否成为可注入上下文的事实由审核流程决定。
        stamp = now()
        previous = await self._load(supersedes_id, session) if supersedes_id else None
        if previous and previous["status"] not in {"active", "quarantined"}:
            raise ValueError("Only active or quarantined memories can be revised")
        memory = {
            "id": uid(),
            "project_id": self.project_id,
            "title": title.strip()[:120] or "Memory",
            "summary": summary.strip(),
            "content": content.strip(),
            "created_at": stamp,
            "updated_at": stamp,
            "last_accessed_at": stamp,
            "access_count": 0,
            "revision": int(previous.get("revision", 0)) + 1 if previous else 1,
            "lineage_id": previous.get("lineage_id", previous["id"]) if previous else None,
            "supersedes_id": supersedes_id,
            "source_ref": (source_ref or reason).strip(),
            "source_type": source_type,
            "memory_kind": memory_kind if memory_kind in {"semantic", "episodic"} else "semantic",
            "source_events": source_events or [],
            "source_run_ids": source_run_ids or ([source_ref] if source_type == "run" and source_ref else []),
            "source_user_run_ids": source_user_run_ids or [],
            "applicability": applicability.strip(),
            "core_key": core_key,
            "risk_flags": scan_knowledge("\n".join((title, summary, content))),
            "status": "candidate",
            "last_update_reason": reason,
            "archive_reason": None,
        }
        memory["lineage_id"] = memory["lineage_id"] or memory["id"]
        await self.repository.create(memory, session)
        return memory

    async def _load(self, memory_id: str, session: Any = None) -> dict[str, Any]:
        memory = await self.repository.get(memory_id, session)
        if memory is None:
            raise KeyError("memory not found")
        return memory

    async def get(self, memory_id: str, *, touch: bool = True) -> dict[str, Any]:
        if not touch:
            return await self._load(memory_id)
        async with self.db.write_session() as session:
            memory = await self._load(memory_id, session)
            memory["access_count"] = int(memory.get("access_count", 0)) + 1
            memory["last_accessed_at"] = now()
            await self.repository.save(memory, session)
        return memory

    async def update(
        self, memory_id: str, *, title: str | None = None, summary: str | None = None, content: str | None = None,
        reason: str = "agent_tool", source_ref: str | None = None, source_type: str | None = None,
    ) -> dict[str, Any]:
        async with self.db.write_session() as session:
            memory = await self._load(memory_id, session)
            if memory["status"] in {"active", "quarantined"}:
                return await self.create(
                    title=title if title is not None else memory["title"],
                    summary=summary if summary is not None else memory["summary"],
                    content=content if content is not None else memory["content"],
                    reason=reason, source_ref=source_ref or reason, applicability=memory.get("applicability", "user"),
                    supersedes_id=memory_id, core_key=memory.get("core_key"), source_type=source_type or memory.get("source_type", "manual"),
                    memory_kind=memory.get("memory_kind", "semantic"), source_events=memory.get("source_events", []),
                    source_run_ids=list(dict.fromkeys([*memory.get("source_run_ids", []),
                        *([source_ref] if source_type == "run" and source_ref else [])])),
                    source_user_run_ids=memory.get("source_user_run_ids", []), session=session,
                )
            if memory["status"] != "candidate":
                raise ValueError("Only a candidate or active memory can be updated")
            if title is not None:
                memory["title"] = title.strip()[:120]
            if summary is not None:
                memory["summary"] = summary.strip()
            if content is not None:
                memory["content"] = content.strip()
            memory["revision"] = int(memory.get("revision", 1)) + 1
            memory["updated_at"] = now()
            memory["last_update_reason"] = reason
            if source_ref:
                memory["source_ref"] = source_ref
            if source_type:
                memory["source_type"] = source_type
            memory["risk_flags"] = scan_knowledge("\n".join((memory["title"], memory["summary"], memory["content"])))
            await self.repository.save(memory, session)
            return memory

    async def approve(self, memory_id: str, *, reviewer: str, checks: dict[str, bool]) -> dict[str, Any]:
        required = {"relevance", "source", "applicability", "sensitive_information", "prompt_injection"}
        if not reviewer.strip() or not required.issubset(checks) or not all(checks[key] is True for key in required):
            raise ValueError("Reviewer and all five review checks are required")
        async with self.db.write_session() as session:
            memory = await self._load(memory_id, session)
            await self._activate(memory, {"method": "manual", "reviewer": reviewer.strip(), "checks": checks}, session)
        await self.maintain()
        return memory

    async def _activate(self, memory: dict, review: dict, session: Any) -> None:
        if memory["status"] != "candidate":
            raise ValueError("Only a candidate can be approved")
        memory["risk_flags"] = scan_knowledge("\n".join(str(memory.get(key) or "") for key in ("title", "summary", "content", "applicability")))
        if any(memory["risk_flags"].values()):
            raise ValueError("Candidate contains a secret or instruction pattern; revise it before approval")
        if memory.get("source_type") == "run" and not await self.repository.source_run_exists(memory["source_ref"], session):
            raise ValueError("Candidate source run cannot be verified")
        for source_run in memory.get("source_run_ids", []):
            if not await self.repository.source_run_exists(source_run, session):
                raise ValueError("Candidate source run cannot be verified")
        previous_id = memory.get("supersedes_id")
        stamp = now()
        if previous_id:
            previous = await self.repository.get(previous_id, session)
            if not previous or previous["status"] not in {"active", "quarantined"}:
                raise ValueError("The replaced memory is no longer current")
            if _core_key(previous.get("core_key") or "") != _core_key(memory.get("core_key") or ""):
                await self._remove_core_for(previous, session)
            previous.update(status="superseded", replaced_by_id=memory["id"], updated_at=stamp)
            await self.repository.save(previous, session)
        memory.update(status="active", review={**review, "reviewed_at": stamp}, updated_at=stamp)
        await self.repository.save(memory, session)
        if memory.get("core_key"):
            await self._set_core(memory, session)

    async def auto_review(self, memory: dict, *, mode: str, review_required: bool, session: Any) -> dict:
        """Only the trajectory learner calls this, inside its existing write transaction.

        Automatic review checks provenance and risk patterns, not factual truth.
        Failed gates leave the record as a candidate; no human checks are fabricated.
        """
        if mode == "manual":
            return memory
        reason = "model_requested_review" if review_required else None
        if (memory.get("status") != "candidate" or memory.get("source_type") != "run"
                or memory.get("project_id") in {None, "user"} or memory.get("project_id") != self.project_id
                or memory.get("last_update_reason") not in {"trajectory_extraction", "trajectory_consolidation"}):
            reason = "not_eligible_for_auto_review"
        elif mode == "selective" and memory.get("core_key"):
            reason = "core_memory"
        if not reason and memory.get("supersedes_id"):
            previous = await self.repository.get(memory["supersedes_id"], session)
            if not previous or previous["status"] != "active":
                reason = "previous_version_not_active"
            elif mode == "selective" and (previous.get("review") or {}).get("method") != "automatic":
                reason = "human_reviewed_version"
        text = "\n".join(str(memory.get(key) or "") for key in
                         ("title", "summary", "content", "applicability", "core_key"))
        if not reason and any(scan_knowledge(text).values()):
            reason = "risk_pattern"
        if not reason:
            runs = set(memory.get("source_run_ids", []))
            user_runs = set(memory.get("source_user_run_ids", []))
            current_run = memory.get("source_ref")
            if not runs or current_run not in runs or not user_runs <= runs:
                reason = "invalid_source_runs"
            else:
                for run_id in runs:
                    if not await self.repository.source_run_exists(run_id, session):
                        reason = "invalid_source_runs"
                        break
            user_support = False
            episodic = memory.get("memory_kind") == "episodic"
            success_steps: dict[str, int] = {}
            verify_after: dict[str, int] = {}
            if not reason:
                for run_id in user_runs:
                    message = await self.repository.source_user_message(run_id, session)
                    if not message or not message.strip() or any(scan_knowledge(message).values()):
                        reason = "invalid_user_source"
                        break
                    user_support = user_support or run_id == current_run
            if not reason:
                for ref in memory.get("source_events", []):
                    if ref["run_id"] not in runs:
                        reason = "invalid_event_source"
                        break
                    event = await self.repository.source_event(ref["run_id"], ref["event_id"], session)
                    if not event:
                        reason = "invalid_event_source"
                        break
                    result = event.get("tool_result") or {}
                    if event.get("type") != "tool_result":
                        continue
                    name = str(result.get("tool_name") or "")
                    current = ref["run_id"] == current_run
                    step = 0
                    if episodic:
                        step = event.get("step", 0)
                        if result.get("outcome") == "uncertain":
                            reason = "uncertain_tool_outcome"
                            break
                        if (not is_observation_tool(name) or type(step) is not int or step < 1
                                or not isinstance(result.get("success"), bool)):
                            reason = "insufficient_current_evidence"
                            break
                        # Citations may be reordered. Parallel results share a step, and
                        # previous Runs' step numbers are not comparable to this Run's.
                        if not result["success"] or (not current and not memory.get("supersedes_id")):
                            verify_after[name] = max(verify_after.get(name, 0), step if current else 0)
                    if not current or result.get("success") is not True:
                        continue
                    output = "\n".join(str(result.get(key) or "") for key in ("output", "error")).strip()
                    if (not is_observation_tool(name)
                            or result.get("outcome") == "uncertain" or not output
                            or any(scan_knowledge(output).values())):
                        continue
                    success_steps[name] = max(success_steps.get(name, 0), step)
            if not reason:
                if memory.get("core_key") and not user_support:
                    supported = False
                elif episodic:
                    supported = bool(success_steps) and all(
                        success_steps.get(name, 0) > step for name, step in verify_after.items()
                    )
                else:
                    supported = user_support or bool(success_steps)
                if not supported:
                    reason = "insufficient_current_evidence"
        if reason:
            memory["auto_review"] = {"decision": "manual_required", "reason": reason, "mode": mode}
            await self.repository.save(memory, session)
            return memory
        memory["auto_review"] = {"decision": "activated", "mode": mode}
        await self._activate(memory, {"method": "automatic", "reviewer": "trajectory_policy",
            "checks": {"source": True, "risk_patterns": True, "scope": True},
            "factual_verification": False, "mode": mode}, session)
        return memory

    async def quarantine(self, memory_id: str, reason: str) -> dict[str, Any]:
        if not reason.strip():
            raise ValueError("A quarantine reason is required")
        async with self.db.write_session() as session:
            memory = await self._load(memory_id, session)
            if memory["status"] not in {"candidate", "active"}:
                raise ValueError("Only a candidate or active memory can be quarantined")
            if memory["status"] == "active":
                await self._remove_core_for(memory, session)
            memory.update(status="quarantined", quarantine_reason=reason.strip(), updated_at=now())
            await self.repository.save(memory, session)
        return memory

    async def history(self, memory_id: str) -> builtins.list[dict[str, Any]]:
        item = await self.get(memory_id, touch=False)
        return [
            memory for memory in await self.repository.list()
            if memory.get("lineage_id", memory.get("id")) == item.get("lineage_id", item["id"])
        ]

    async def archive(self, memory_id: str, reason: str = "agent_tool") -> dict[str, Any]:
        async with self.db.write_session() as session:
            memory = await self._load(memory_id, session)
            if memory["status"] != "active":
                raise ValueError("Only an active memory can be archived")
            memory.update(status="archived", archive_reason=reason, updated_at=now())
            memory["revision"] = int(memory.get("revision", 1)) + 1
            await self.repository.save(memory, session)
            await self._remove_core_for(memory, session)
        return memory

    async def active(self) -> builtins.list[dict[str, Any]]:
        return await self.repository.list("active")

    async def index(self) -> str:
        return "\n".join(
            f"- {memory['id']}: {memory.get('title', '')} — {memory.get('summary', '')}"
            for memory in await self.active()
        )

    async def _core_entries(self, session: Any = None) -> dict[str, Any]:
        data = await self.db.get_json(self._key("core_memory_entries"), {}, session)
        return data if isinstance(data, dict) else {}

    async def core_entries(self) -> dict[str, str]:
        return {entry["key"]: str(entry.get("value", "")) for entry in await self.core_entries_detailed()}

    async def core_entries_detailed(self) -> builtins.list[dict[str, Any]]:
        entries = await self._core_entries()
        legacy = {key for key, entry in entries.items() if not isinstance(entry, dict) or not entry.get("memory_id")}
        if legacy:
            # Old projections had no owner ID. Hide values known to come only
            # from a non-active record, while keeping standalone legacy entries.
            active: set[tuple[str, str]] = set()
            inactive: set[tuple[str, str]] = set()
            for memory in await self.repository.list():
                key = _core_key(memory.get("core_key") or "")
                if key in legacy:
                    targets = active if memory["status"] == "active" else inactive
                    targets.add((key, str(memory.get("content", "")).strip()))
            inactive.difference_update(active)
            for key in legacy:
                raw = entries[key]
                value = str(raw.get("value", "")) if isinstance(raw, dict) else str(raw)
                if (key, value) in inactive:
                    del entries[key]
        result = []
        for key, raw in sorted(entries.items()):
            if isinstance(raw, dict):
                result.append({"key": key, **{name: value for name, value in raw.items() if name != "memory_id"}})
            else:
                result.append({"key": key, "value": str(raw), "revision": 1, "updated_at": None})
        return result

    async def render_core(self) -> str:
        entries = await self.core_entries()
        return "\n".join(f"- {key}: {value}" for key, value in sorted(entries.items()))

    async def _set_core(self, memory: dict, session: Any) -> None:
        key = _core_key(memory["core_key"])
        if not key:
            raise ValueError("core memory key is required")
        entries = await self._core_entries(session)
        previous = entries.get(key)
        revision = int(previous.get("revision", 0)) + 1 if isinstance(previous, dict) else 1
        entries[key] = {
            "value": memory["content"].strip(), "revision": revision, "updated_at": memory["updated_at"],
            "reviewed": True, "memory_id": memory["id"],
        }
        await self.db.set_json(self._key("core_memory_entries"), entries, session)

    async def _remove_core_for(self, memory: dict, session: Any) -> None:
        key = _core_key(memory.get("core_key") or "")
        if not key:
            return
        entries = await self._core_entries(session)
        entry = entries.get(key)
        if entry is None:
            return
        owner = entry.get("memory_id") if isinstance(entry, dict) else None
        value = entry.get("value") if isinstance(entry, dict) else entry
        if owner == memory["id"] or (not owner and value == memory["content"].strip()):
            del entries[key]
            await self.db.set_json(self._key("core_memory_entries"), entries, session)

    async def remove_core(self, key: str) -> dict[str, str]:
        normalized = _core_key(key)
        async with self.db.write_session() as session:
            entries = await self._core_entries(session)
            if normalized in entries:
                del entries[normalized]
                await self.db.set_json(self._key("core_memory_entries"), entries, session)
        return await self.core_entries()

    async def maintain(self, model: ReflectionModel | None = None) -> builtins.list[dict[str, Any]]:
        memories = await self.active()
        if len(memories) <= self.max_active:
            return []
        # Core preferences are not capacity-eviction candidates. The input budget,
        # rather than the number of active rows, controls model context.
        memories.sort(key=self._retention_score)
        candidates = [item for item in memories if not item.get("core_key")]
        candidates = candidates[: min(len(candidates), max(20, len(memories) - self.max_active + 10))]
        if not candidates:
            return []
        if model is None:
            await self.db.set_json(self._key("memory_maintenance_state"), {
                "last_run_at": now(), "archived": 0, "deferred": len(memories) - self.max_active,
                "reason": "maintenance_model_unavailable",
            })
            return []
        prompt = (
            "Memory capacity is full. Decide which of the listed candidate memories to archive or defer. "
            "Never invent IDs. Prefer defer when uncertain. Return strict JSON: "
            '{"decisions":[{"id":"candidate-id","action":"archive|defer","reason":"..."}]}. '
            f"Archive at most {len(memories) - self.max_active} memories. Archived memories remain recoverable.\n\n"
            + dumps([{
                "id": item["id"], "title": item.get("title"), "summary": item.get("summary"),
                "access_count": item.get("access_count"), "updated_at": item.get("updated_at"),
            } for item in candidates])
        )
        try:
            decisions = self._json_object(await model(prompt)).get("decisions", [])
        except Exception as exc:
            await self.db.set_json(self._key("memory_maintenance_state"), {
                "last_run_at": now(), "archived": 0, "deferred": len(memories) - self.max_active,
                "reason": f"model_failed: {type(exc).__name__}",
            })
            return []
        candidate_ids = {item["id"] for item in candidates}
        archived: builtins.list[dict[str, Any]] = []
        seen: set[str] = set()
        for decision in decisions if isinstance(decisions, list) else []:
            if not isinstance(decision, dict):
                continue
            memory_id = str(decision.get("id") or "")
            if memory_id in seen or memory_id not in candidate_ids:
                continue
            seen.add(memory_id)
            if decision.get("action") == "archive" and len(archived) < len(memories) - self.max_active:
                archived.append(await self.archive(memory_id, f"capacity_maintenance: {str(decision.get('reason') or '')[:200]}"))
        await self.db.set_json(self._key("memory_maintenance_state"), {
            "last_run_at": now(), "archived": len(archived),
            "deferred": max(0, len(memories) - len(archived) - self.max_active),
        })
        return archived

    @staticmethod
    def should_reflect(user_text: str, assistant_text: str) -> bool:
        joined = f"{user_text}\n{assistant_text}".strip()
        if len(joined) < 12:
            return False
        durable_markers = (
            "prefer",
            "always",
            "remember",
            "my name",
            "i am",
            "decided",
            "constraint",
            "偏好",
            "以后",
            "记住",
            "我的",
            "决定",
            "约束",
            "长期",
        )
        return len(joined) >= 240 or any(marker in joined.lower() for marker in durable_markers)

    async def reflect(self, *, user_text: str, assistant_text: str, model: ReflectionModel, run_id: str | None = None) -> builtins.list[dict[str, Any]]:
        prompt = (
            "Extract only stable user preferences, durable facts, important decisions, or reusable knowledge from this run. "
            "Do not store transient task details. Return strict JSON: "
            '{"memories":[{"title":"...","summary":"...","content":"..."}],"core_updates":{"key":"value"}}.\n\n'
            f"USER:\n{user_text[-12000:]}\n\nASSISTANT:\n{assistant_text[-12000:]}"
        )
        raw = await model(prompt)
        payload = self._json_object(raw)
        created: builtins.list[dict[str, Any]] = []
        for item in payload.get("memories", [])[:5]:
            if not isinstance(item, dict) or not item.get("content"):
                continue
            if float(item.get("confidence", 1.0)) < 0.6:
                continue
            duplicate = await self._find_duplicate(str(item.get("title", "")), str(item.get("summary", "")))
            if duplicate:
                created.append(
                    await self.update(
                        duplicate["id"],
                        summary=str(item.get("summary", duplicate.get("summary", ""))),
                        content=str(item["content"]),
                        reason="post_run_reflection",
                        source_ref=run_id or "post_run_reflection",
                        source_type="run" if run_id else "manual",
                    )
                )
            else:
                created.append(
                    await self.create(
                        title=str(item.get("title", "Memory")),
                        summary=str(item.get("summary", "")),
                        content=str(item["content"]),
                        reason="post_run_reflection",
                        source_ref=run_id or "post_run_reflection",
                        source_type="run" if run_id else "manual",
                    )
                )
        updates = payload.get("core_updates", {})
        if isinstance(updates, dict):
            for key, value in list(updates.items())[:10]:
                existing = await self._find_core_candidate(str(key))
                if existing:
                    created.append(await self.update(
                        existing["id"], content=str(value), reason="post_run_reflection",
                        source_ref=run_id or "post_run_reflection",
                    ))
                else:
                    current = await self.core_entries()
                    if current.get(_core_key(str(key))) == str(value):
                        continue
                    previous = await self._find_core_active(str(key))
                    created.append(await self.create(
                        title=f"Core memory: {key}", summary=f"Stable preference or fact: {key}",
                        content=str(value), reason="post_run_reflection", source_ref=run_id or "post_run_reflection",
                        source_type="run" if run_id else "manual", core_key=str(key),
                        supersedes_id=previous["id"] if previous else None,
                    ))
        return created

    async def _find_core_candidate(self, key: str) -> dict[str, Any] | None:
        return next((item for item in await self.repository.list("candidate") if item.get("core_key") == key), None)

    async def _find_core_active(self, key: str) -> dict[str, Any] | None:
        return next((item for item in await self.active() if item.get("core_key") == key), None)

    async def _find_duplicate(self, title: str, summary: str) -> dict[str, Any] | None:
        target = self._terms(title + " " + summary)
        if not target:
            return None
        for item in await self.repository.list("candidate", "active", candidates_first=True):
            terms = self._terms(str(item.get("title", "")) + " " + str(item.get("summary", "")))
            if terms and len(target & terms) / max(1, len(target | terms)) >= 0.72:
                return item
        return None

    @staticmethod
    def _retention_score(memory: dict[str, Any]) -> tuple[float, str]:
        access = int(memory.get("access_count", 0))
        updated = str(memory.get("updated_at", ""))
        try:
            age_days = max(0.0, (datetime.now(UTC) - datetime.fromisoformat(updated.replace("Z", "+00:00"))).total_seconds() / 86400)
        except (TypeError, ValueError):
            age_days = 365.0
        score = math.log1p(access) * 2.0 + max(0.0, 4.0 - age_days / 30.0) + min(2.0, int(memory.get("revision", 1)) / 3)
        return score, updated

    @staticmethod
    def _terms(text: str) -> set[str]:
        return {part.lower() for part in text.replace("，", " ").replace("。", " ").split() if len(part) > 1}

    @staticmethod
    def _json_object(raw: str) -> dict[str, Any]:
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end < start:
            return {}
        try:
            value = json.loads(text[start : end + 1])
            return value if isinstance(value, dict) else {}
        except json.JSONDecodeError:
            return {}
