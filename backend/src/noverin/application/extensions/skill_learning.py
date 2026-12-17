from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from ...harness.memory.service import is_observation_tool
from ...harness.memory.wiki import scan_knowledge
from ...harness.tools.names import canonical_tool_name
from ...database.repositories.events import RunEventRepository
from ...database.repositories.runs import RunRepository
from ...database.repositories.skill_learning import (
    SkillLearningRepository,
)
from ...database.session import Database
from ...util import loads, now, uid

DistillationModel = Callable[[str], Awaitable[str]]


class SkillLearningService:
    """从重复成功的工具轨迹提炼 Skill 候选；候选必须审核，不会自动启用。"""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.repository = SkillLearningRepository(db)
        self.events = RunEventRepository(db)
        self.runs = RunRepository(db)

    async def learn(
        self,
        run: dict[str, Any],
        *,
        model: DistillationModel | None = None,
        existing_skills: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        if run.get("status") != "completed" or run.get("mode") == "plan":
            return None
        snapshot = loads(run.get("config_json"), {})
        if snapshot.get("memory_enabled") is False or snapshot.get("memory_skill_learning") is False:
            return None
        processed_key = f"skill_learning_processed:{run['id']}"
        if await self.db.get_json(processed_key, False):
            return None
        calls: list[dict[str, Any]] = []
        successful: set[str] = set()
        outcomes: dict[str, str] = {}
        for event in await self.events.replay(run["id"]):
            if event["type"] == "tool_call" and isinstance(event.get("tool_call"), dict):
                calls.append(event["tool_call"])
            elif event["type"] == "tool_result":
                result = event.get("tool_result") or {}
                if result.get("success") is True and result.get("outcome") != "uncertain" and result.get("tool_call_id"):
                    successful.add(str(result["tool_call_id"]))
                    outcomes[str(result["tool_call_id"])] = str(result.get("output") or "")[-1200:]
        calls = [call for call in calls if str(call.get("id")) in successful]
        # 单次读取不能算可复用流程，至少需要两个有效操作步骤。
        useful = [call for call in calls if is_observation_tool(canonical_tool_name(call.get("name", "")))]
        if len(useful) < 2:
            await self.db.set_json(processed_key, True)
            return None

        tool_names = [str(call.get("name") or "unknown") for call in useful]
        signature_source = "\n".join(
            f"{call.get('name')}:{','.join(sorted((call.get('arguments') or {}).keys()))}"
            for call in useful
        )
        project_id = run.get("project_id")
        if project_id:
            signature_source = f"{project_id}\n{signature_source}"
        signature = hashlib.sha256(signature_source.encode()).hexdigest()
        similar = await self._similar_candidate(tool_names, project_id)
        if similar is not None:
            signature = similar["id"]
        candidate = await self.repository.get(signature)
        stamp = now()
        if candidate is not None:
            if candidate.get("status") in {"approved", "promoted", "quarantined"}:
                await self.db.set_json(processed_key, True)
                return None
            candidate["success_count"] = int(candidate.get("success_count", 1)) + 1
            candidate["last_run_id"] = run["id"]
            candidate["updated_at"] = stamp
            candidate["example_run_ids"] = list(dict.fromkeys([*candidate.get("example_run_ids", []), run["id"]]))[-8:]
        else:
            title = self._title(run.get("user_message", ""), tool_names)
            candidate = {
                "id": signature,
                "project_id": project_id,
                "name": self._slug(title),
                "title": title,
                "description": f"Reusable workflow using: {', '.join(tool_names)}",
                "tool_sequence": tool_names,
                "tool_counts": dict(Counter(tool_names)),
                "evidence": [],
                "success_count": 1,
                "first_run_id": run["id"],
                "last_run_id": run["id"],
                "example_run_ids": [run["id"]],
                "created_at": stamp,
                "updated_at": stamp,
            }
        status = "ready" if candidate["success_count"] >= 2 else "observing"
        candidate["status"] = status
        candidate["instructions"] = self._instructions(candidate, useful)
        candidate["evidence"] = self._evidence(useful, outcomes, run["id"])
        candidate["confidence"] = min(0.95, 0.35 + candidate["success_count"] * 0.2 + min(len(useful), 5) * 0.05)
        candidate["action"] = self._overlap_action(candidate, existing_skills or [])
        if status == "ready" and model is not None:
            distilled = await self._distill(candidate, model)
            if distilled:
                candidate.update(distilled)
        candidate["risk_flags"] = scan_knowledge(
            "\n".join(str(candidate.get(key) or "") for key in ("title", "description", "instructions", "applicability"))
        )
        await self.repository.record_candidate(candidate, processed_key)
        return candidate

    async def scan_completed_runs(
        self, *, existing_skills: list[dict[str, Any]] | None = None, limit: int = 100,
        skills_for_project: Callable[[str], Awaitable[list[dict[str, Any]]]] | None = None
    ) -> list[dict[str, Any]]:
        """Catch up old completed runs in bounded batches; each run contributes once."""
        candidates = []
        for run in await self.repository.unprocessed_runs(max(1, min(limit, 500))):
            skills = await skills_for_project(run["project_id"]) if skills_for_project else existing_skills
            candidate = await self.learn(run, existing_skills=skills)
            if candidate:
                candidates.append(candidate)
        return candidates

    async def _similar_candidate(self, tool_names: list[str], project_id: str | None) -> dict[str, Any] | None:
        target = set(tool_names)
        if not target:
            return None
        for candidate in await self.list(project_id=project_id, limit=200):
            if candidate.get("status") in {"approved", "promoted", "quarantined"}:
                continue
            existing = set(candidate.get("tool_sequence") or [])
            if existing and len(target & existing) / len(target | existing) >= 0.8:
                return candidate
        return None

    @staticmethod
    def _evidence(calls: list[dict[str, Any]], outcomes: dict[str, str], run_id: str) -> list[dict[str, Any]]:
        result = []
        for call in calls[:12]:
            arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            result.append(
                {
                    "run_id": run_id,
                    "tool_name": str(call.get("name") or "unknown"),
                    "argument_names": sorted(str(key) for key in arguments)[:12],
                    "outcome_excerpt": outcomes.get(str(call.get("id")), "")[:500],
                }
            )
        return result

    @staticmethod
    def _overlap_action(candidate: dict[str, Any], existing_skills: list[dict[str, Any]]) -> dict[str, Any]:
        candidate_terms = set(re.findall(r"[a-z0-9\u4e00-\u9fff]+", f"{candidate.get('title')} {candidate.get('description')}".lower()))
        best: tuple[float, str] | None = None
        for skill in existing_skills:
            if skill.get("scope") != "project":
                continue
            terms = set(re.findall(r"[a-z0-9\u4e00-\u9fff]+", f"{skill.get('name')} {skill.get('description')}".lower()))
            score = len(candidate_terms & terms) / max(1, len(candidate_terms | terms))
            if best is None or score > best[0]:
                best = (score, str(skill.get("name") or ""))
        if best and best[0] >= 0.55:
            return {"kind": "update", "skill_name": best[1], "overlap": round(best[0], 3)}
        return {"kind": "create", "skill_name": None, "overlap": round(best[0], 3) if best else 0.0}

    @staticmethod
    async def _distill(candidate: dict[str, Any], model: DistillationModel) -> dict[str, Any] | None:
        prompt = (
            "Distill this repeated successful trace into a reusable skill. Do not include secrets, absolute paths, "
            "task-specific values, or claims unsupported by evidence. Return strict JSON with title, description, "
            "instructions, and applicability. Instructions must include verification and failure recovery.\n\n"
            + json.dumps(candidate, ensure_ascii=False)[:20_000]
        )
        try:
            raw = (await model(prompt)).strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
            start, end = raw.find("{"), raw.rfind("}")
            payload = json.loads(raw[start : end + 1])
        except (ValueError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("instructions"), str):
            return None
        instructions = payload["instructions"].strip()
        if len(instructions) < 80 or len(instructions) > 12_000:
            return None
        forbidden = re.compile(r"(?:api[_ -]?key|bearer\s+[a-z0-9]|[A-Z]:\\|/Users/)", re.I)
        if forbidden.search(instructions):
            return None
        return {
            "title": str(payload.get("title") or candidate["title"])[:120],
            "description": str(payload.get("description") or candidate["description"])[:500],
            "instructions": instructions,
            "applicability": str(payload.get("applicability") or "")[:1000],
            "distilled": True,
        }

    async def list(self, *, status: str | None = None, limit: int = 100,
                   project_id: str | None = None) -> list[dict[str, Any]]:
        return await self.repository.list(status=status, project_id=project_id, limit=limit)

    async def get(self, candidate_id: str) -> dict[str, Any]:
        candidate = await self.repository.get(candidate_id)
        if candidate is None:
            raise KeyError(candidate_id)
        return candidate

    async def review(self, candidate_id: str, *, reviewer: str, checks: dict[str, bool]) -> dict[str, Any]:
        required = {"relevance", "source", "applicability", "sensitive_information", "prompt_injection"}
        if not reviewer.strip() or not required.issubset(checks) or not all(checks[key] is True for key in required):
            raise ValueError("Reviewer and all five review checks are required")
        candidate = await self.get(candidate_id)
        if candidate["status"] != "ready":
            raise ValueError("Only a ready candidate can be reviewed")
        run_ids = candidate.get("example_run_ids") or []
        if not run_ids:
            raise ValueError("Candidate has no source runs")
        for run_id in run_ids:
            row = await self.runs.get(str(run_id))
            if not row or row["status"] != "completed":
                raise ValueError("Candidate source run is missing or incomplete")
        candidate["risk_flags"] = scan_knowledge(
            "\n".join(str(candidate.get(key) or "") for key in ("title", "description", "instructions", "applicability"))
        )
        if any(candidate["risk_flags"].values()):
            raise ValueError("Candidate contains a secret or instruction pattern; quarantine it")
        candidate.update(status="approved", review={"reviewer": reviewer.strip(), "checks": checks, "reviewed_at": now()}, updated_at=now())
        await self.repository.change_status(candidate, "ready")
        return candidate

    async def quarantine(self, candidate_id: str, *, reason: str) -> dict[str, Any]:
        if not reason.strip():
            raise ValueError("A quarantine reason is required")
        candidate = await self.get(candidate_id)
        previous_status = candidate["status"]
        if previous_status == "quarantined":
            return candidate
        candidate.update(status="quarantined", quarantine_reason=reason.strip(), updated_at=now())
        await self.repository.change_status(candidate, previous_status)
        return candidate

    @staticmethod
    def _title(user_message: str, tools: list[str]) -> str:
        text = re.sub(r"\s+", " ", user_message).strip()
        return (text[:72] if text else " → ".join(tools[:4])) or "learned workflow"

    @staticmethod
    def _slug(text: str) -> str:
        ascii_words = re.findall(r"[a-z0-9]+", text.lower())
        base = "-".join(ascii_words[:6]) or "learned-workflow"
        return f"{base[:48]}-{uid()[:6]}"

    @staticmethod
    def _instructions(candidate: dict[str, Any], calls: list[dict[str, Any]]) -> str:
        lines = [
            f"Use this workflow when the request matches: {candidate['title']}",
            "",
            "Follow these steps and validate each result before continuing:",
        ]
        for index, call in enumerate(calls, 1):
            args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            safe_keys = ", ".join(sorted(str(key) for key in args)[:8])
            suffix = f" (inputs: {safe_keys})" if safe_keys else ""
            lines.append(f"{index}. Call `{call.get('name', 'unknown')}`{suffix}.")
        lines.extend(["", "Never reuse secrets, absolute user paths, or task-specific values from the examples."])
        return "\n".join(lines)
