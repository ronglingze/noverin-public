from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection

from ..api.protocol import RpcFault, required
from ..database.repositories.automations import AutomationRepository
from ..database.repositories.conversations import ConversationRepository
from ..database.repositories.runs import RunRepository
from ..database.session import Database
from ..util import dumps, now, uid

logger = logging.getLogger(__name__)


class AutomationService:
    def __init__(
        self, db: Database, conversation_lock: asyncio.Lock, *,
        get_project: Callable[..., Awaitable[dict]], get_conversation: Callable[..., Awaitable[Any]],
        execution_snapshot: Callable[..., Awaitable[dict]],
        launch: Callable[[str, dict], Any], track_background: Callable[[asyncio.Task], None],
    ):
        self.db = db
        self.repository = AutomationRepository(db)
        self.run_repository = RunRepository(db)
        self.conversation_lock = conversation_lock
        self.get_project = get_project
        self.get_conversation = get_conversation
        self.execution_snapshot = execution_snapshot
        self.launch = launch
        self.track_background = track_background
        self.triggering_automations: set[str] = set()

    async def list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"automations": await self.repository.list(params.get("project_id"))}

    async def _require(self, aid: str, project_id: str | None, transaction: AsyncConnection | None = None) -> dict:
        item = await self.repository.get(aid, transaction)
        if item is None or (project_id and item["project_id"] != project_id):
            raise RpcFault(-32000, "Automation not found")
        return item

    async def get(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"automation": await self._require(str(required(params, "automation_id")), params.get("project_id"))}

    async def create(self, params: dict[str, Any]) -> dict[str, Any]:
        kind = str(required(params, "kind"))
        if kind not in {"once", "interval", "cron"}:
            raise RpcFault(-32602, "Invalid automation kind")
        conversation_id = params.get("conversation_id")
        conversation = await self.get_conversation(str(conversation_id)) if conversation_id else None
        project = await self.get_project(params if params.get("project_id") or not conversation else {"project_id": conversation["project_id"]})
        if conversation and conversation["project_id"] != project["id"]:
            raise RpcFault(-32602, "Conversation belongs to another project")
        stamp, aid = now(), uid()
        schedule = {
            "kind": kind,
            "run_at": params.get("run_at"),
            "interval_seconds": params.get("interval_seconds"),
            "cron_expr": params.get("cron_expr"),
            "timezone": params.get("timezone", "UTC"),
        }
        next_at = self._next_schedule(schedule, stamp)
        item = {
            "id": aid,
            "title": str(required(params, "title")),
            "prompt": str(required(params, "prompt")),
            "conversation_id": conversation_id,
            "project_id": project["id"],
            "status": "active",
            "schedule": schedule,
            "next_run_at": next_at,
            "last_run_at": None,
            "last_run_id": None,
            "created_at": stamp,
            "updated_at": stamp,
        }
        await self.repository.create(item)
        return {"automation": item}

    def _next_schedule(self, schedule: dict[str, Any], base: str) -> str | None:
        from datetime import UTC, datetime, timedelta
        from zoneinfo import ZoneInfo

        def parse(value: str) -> datetime:
            normalized = value.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)

        if schedule["kind"] == "once":
            run_at = schedule.get("run_at")
            if not run_at:
                raise RpcFault(-32602, "run_at is required")
            try:
                return parse(str(run_at)).isoformat().replace("+00:00", "Z")
            except ValueError as exc:
                raise RpcFault(-32602, "run_at must be an ISO datetime") from exc
        if schedule["kind"] == "interval":
            seconds = int(schedule.get("interval_seconds") or 0)
            if seconds < 1:
                raise RpcFault(-32602, "interval_seconds must be positive")
            return (parse(base) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
        if not schedule.get("cron_expr"):
            raise RpcFault(-32602, "cron_expr is required")
        from croniter import croniter

        try:
            timezone = ZoneInfo(str(schedule.get("timezone") or "UTC"))
        except Exception as exc:
            raise RpcFault(-32602, "timezone must be a valid IANA timezone") from exc
        local_base = parse(base).astimezone(timezone)
        next_local = croniter(schedule["cron_expr"], local_base).get_next(datetime)
        if next_local.tzinfo is None:
            next_local = next_local.replace(tzinfo=timezone)
        return next_local.astimezone(UTC).isoformat().replace("+00:00", "Z")

    async def _automation_state(self, aid: str, status: str, project_id: str | None) -> dict[str, Any]:
        async with self.conversation_lock, self.db.write_transaction() as transaction:
            item = await self._require(aid, project_id, transaction)
            allowed = {"active": {"paused", "cancelled"}, "paused": {"active", "cancelled"}}
            if status not in allowed.get(item["status"], set()):
                raise RpcFault(-32001, f"Cannot change automation from {item['status']} to {status}")
            item["status"], item["updated_at"] = status, now()
            item["next_run_at"] = self._next_schedule(item["schedule"], item["updated_at"]) if status == "active" else None
            await self.repository.save(item, transaction)
        return {"automation": item}

    async def pause(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._automation_state(str(required(params, "automation_id")), "paused", params.get("project_id"))

    async def resume(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._automation_state(str(required(params, "automation_id")), "active", params.get("project_id"))

    async def cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._automation_state(str(required(params, "automation_id")), "cancelled", params.get("project_id"))

    async def schedule(self) -> None:
        while True:
            try:
                await asyncio.sleep(1)
                for item in await self.repository.due(now()):
                    if item["id"] in self.triggering_automations:
                        continue
                    self.triggering_automations.add(item["id"])
                    task = asyncio.create_task(self._trigger_automation(item))
                    self.track_background(task)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Automation scheduler tick failed")
                await asyncio.sleep(2)

    async def _trigger_automation(self, item: dict[str, Any]) -> None:
        try:
            async with self.conversation_lock:
                run = await self.claim(item["id"])
            if run is None:
                return
            self.launch(run["id"], run)
        finally:
            self.triggering_automations.discard(item["id"])

    async def claim(self, automation_id: str) -> dict[str, Any] | None:
        """Claim a due occurrence and create its message/run in one SQLite transaction."""
        async with self.db.write_transaction() as db:
            item = await self.repository.get(automation_id, db)
            if item is None:
                return None
            stamp = now()
            scheduled_for = item.get("next_run_at")
            if item["status"] != "active" or not scheduled_for or scheduled_for > stamp:
                return None
            if await self.repository.has_active_run(automation_id, db):
                if item["schedule"]["kind"] != "once":
                    item["next_run_at"] = self._next_schedule(item["schedule"], stamp)
                    item["updated_at"] = stamp
                    await self.repository.save(item, db)
                return None
            # Uniqueness on scheduled_for prevents duplicate claims across scheduler restarts.
            if await self.repository.has_occurrence(automation_id, scheduled_for, db):
                return None
            project_id = item["project_id"]
            cid = item.get("conversation_id")
            if cid:
                if await ConversationRepository.project_for(db, cid) != project_id:
                    raise ValueError("Automation conversation belongs to another project")
                if await self.run_repository.has_active(cid, db):
                    return None
            else:
                cid = uid()
                await ConversationRepository.insert(db, cid, project_id, item["title"][:120], stamp)
                item["conversation_id"] = cid
            await ConversationRepository.append_message(
                db, cid, {"role": "user", "content": item["prompt"]}, stamp, None,
            )
            rid = uid()
            run = {
                "id": rid, "conversation_id": cid, "status": "pending", "user_message": item["prompt"],
                "created_at": stamp, "started_at": None, "updated_at": stamp, "completed_at": None,
                "error": None, "stop_reason": None, "recovered_from_run_id": None,
                "source": "automation", "source_id": automation_id, "scheduled_for": scheduled_for,
                "triggered_at": stamp, "mode": "normal",
                "project_id": project_id,
                "config_json": dumps(await self.execution_snapshot(project_id, cid, db)),
            }
            await RunRepository.insert(db, run)
            trigger_id = hashlib.sha256(f"{automation_id}\0{scheduled_for}".encode()).hexdigest()
            await self.repository.add_occurrence(trigger_id, run, db)
            item["last_run_at"], item["last_run_id"] = stamp, rid
            if item["schedule"]["kind"] == "once":
                item["status"], item["next_run_at"] = "completed", None
            else:
                item["next_run_at"] = self._next_schedule(item["schedule"], stamp)
            item["updated_at"] = stamp
            await self.repository.save(item, db)
            return run
