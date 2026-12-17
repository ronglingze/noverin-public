"""Background experience extraction, consolidation and skill learning."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from ..harness.memory.learning import MemoryLearner
from ..harness.memory.retrieval import MemoryPolicy
from ..harness.memory.service import MemoryService, is_observation_tool
from ..config import Settings
from ..llm.client import ModelClient
from ..util import loads
from .extensions.skill_learning import SkillLearningService
from .extensions.skills import ExtensionService


async def process_completed_run(
    run: dict[str, Any], result: dict[str, Any], *, settings: Settings,
    memory_for_project: Callable[[str], MemoryService], extensions: ExtensionService,
    skill_learning: SkillLearningService, role_config: Callable[..., Awaitable[dict[str, Any] | None]],
    emit: Callable[..., Awaitable[dict]], record_usage: Callable[..., Awaitable[None]],
    replay: Callable[[str], Awaitable[list[dict]]],
    related: Callable[[str, str, MemoryPolicy], Awaitable[list[dict]]],
) -> None:
    policy = MemoryPolicy.from_snapshot(loads(run.get("config_json"), {}))
    if not policy.enabled or run.get("mode") == "plan":
        return
    memory = memory_for_project(run["project_id"])
    try:
        await emit(run, "post_run_started", message=None, tool_call=None, tool_result=None, usage=None)
        config = await role_config("reflection", run=run)
        maintenance_config = await role_config("maintenance", run=run)
        memories: list[dict[str, Any]] = []
        final_text = (result.get("final_message") or {}).get("content") or ""
        completed = run.get("status") == "completed"

        async def generate(prompt: str, config: dict, role: str) -> str:
            reply = await ModelClient(settings, config).complete(
                [{"role": "user", "content": prompt}], [], [], max_output_tokens=4096)
            await record_usage(run, role, reply.usage, config)
            return reply.content or "{}"

        if config is not None and policy.extraction != "off":
            if policy.extraction == "dialogue":
                if completed and final_text and memory.should_reflect(run["user_message"], final_text):
                    memories = await memory.reflect(
                        user_text=run["user_message"], assistant_text=final_text,
                        model=lambda prompt: generate(prompt, config, "memory_reflection"), run_id=run["id"],
                    )
            else:
                events = await replay(run["id"])
                useful = any(event.get("type") == "tool_result" and is_observation_tool(
                    str((event.get("tool_result") or {}).get("tool_name") or "")) for event in events)
                raw = await memory.db.get_json(f"memory_learning:{run['id']}", {})
                if "raw" in raw or useful or (completed and memory.should_reflect(run["user_message"], final_text)):
                    memories = await MemoryLearner(memory).learn(
                        run=run, final_text=final_text, events=events, policy=policy,
                        extract=lambda prompt: generate(prompt, config, "memory_extraction"),
                        consolidate=(lambda prompt: generate(prompt, maintenance_config, "memory_consolidation"))
                        if maintenance_config is not None and policy.consolidation else None,
                        related=lambda query: related(run["project_id"], query, policy),
                    )
        if policy.retrieval == "legacy":
            await memory.maintain(
                (lambda prompt: generate(prompt, maintenance_config, "memory_maintenance"))
                if maintenance_config is not None else None)
        candidate = None
        if completed and policy.skill_learning:
            distill_config = await role_config("skill_learning", run=run)
            async with extensions.skill_learning_lock:
                candidate = await skill_learning.learn(
                    run, model=(lambda prompt: generate(prompt, distill_config, "skill_learning"))
                    if distill_config is not None else None,
                    existing_skills=await extensions.skills_for_project(run["project_id"]),
                )
        await emit(run, "post_run_completed", message=None, tool_call=None, tool_result=None, usage=None,
            post_run={"memories_created_or_updated": [item["id"] for item in memories],
                      "memories_auto_activated": [item["id"] for item in memories if
                          (item.get("review") or {}).get("method") == "automatic" and item["status"] == "active"],
                      "memories_pending_review": [item["id"] for item in memories if item["status"] == "candidate"],
                      "skill_candidate": candidate, "memory_policy": policy.__dict__})
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await emit(run, "post_run_failed", message=None, tool_call=None, tool_result=None, usage=None,
                   error={"type": type(exc).__name__, "message": str(exc)})
