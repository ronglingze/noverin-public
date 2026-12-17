import hashlib
import json

from sqlalchemy import select

from ...util import dumps, now
from ..models.execution import ToolExecutionModel
from ..session import Database


class ToolExecutionRepository:
    def __init__(self, database: Database):
        self.database = database

    async def begin(self, run_id: str, step: int, call: dict) -> None:
        async with self.database.sessions.begin() as session:
            session.add(ToolExecutionModel(
                run_id=run_id, step=step, call_id=call["id"], name=call["name"], status="started", updated_at=now(),
            ))

    async def claim(self, run_id: str, step: int, call: dict, mode: str) -> dict:
        """Atomically reserve the original invocation; never infer identity from arguments."""
        def digest(value: object) -> str:
            encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

        key = digest([run_id, step, call["id"]])
        request_hash = digest([mode, call["name"], call["arguments"]])
        async with self.database.write_session() as session:
            execution = await session.get(ToolExecutionModel, (run_id, step, call["id"]))
            if execution is not None:
                if execution.idempotency_key != key or execution.request_hash != request_hash:
                    return {"status": "conflict"}
                return {"status": execution.status, "result_json": execution.result_json}
            session.add(ToolExecutionModel(
                run_id=run_id, step=step, call_id=call["id"], name=call["name"],
                status="started", updated_at=now(), idempotency_key=key, request_hash=request_hash,
            ))
            return {"status": "claimed"}

    async def record_recovery_intent(self, run_id: str, step: int, call_id: str, intent: dict) -> None:
        async with self.database.write_session() as session:
            execution = await session.get(ToolExecutionModel, (run_id, step, call_id))
            if execution is None or execution.status != "started":
                raise RuntimeError("Cannot record recovery intent for a tool call that is not started")
            execution.recovery_json = dumps(intent)
            execution.updated_at = now()

    async def after_checkpoint(self, run_id: str, guard_step: int) -> list[dict]:
        async with self.database.sessions() as session:
            rows = (await session.scalars(select(ToolExecutionModel).where(
                ToolExecutionModel.run_id == run_id, ToolExecutionModel.step >= guard_step,
            ).order_by(ToolExecutionModel.step, ToolExecutionModel.call_id))).all()
            return [{
                "step": row.step, "call_id": row.call_id, "name": row.name, "status": row.status,
                "result_json": row.result_json, "recovery_json": row.recovery_json,
                "reconciled_at": row.reconciled_at,
            } for row in rows]

    async def mark_reconciled(
        self, run_id: str, step: int, call_id: str, status: str, result_json: str,
    ) -> None:
        async with self.database.sessions.begin() as session:
            execution = await session.get(ToolExecutionModel, (run_id, step, call_id))
            if execution is None:
                raise RuntimeError(f"Missing tool execution {run_id}/{step}/{call_id}")
            execution.status = status
            execution.result_json = result_json
            execution.reconciled_at = now()
            execution.updated_at = now()

    async def finish(
        self, run_id: str, step: int, call_id: str, status: str, *, result_json: str | None = None,
    ) -> None:
        async with self.database.sessions.begin() as session:
            execution = await session.get(ToolExecutionModel, (run_id, step, call_id))
            if execution is None:
                raise RuntimeError(f"Missing tool execution {run_id}/{step}/{call_id}")
            execution.status = status
            execution.result_json = result_json
            execution.updated_at = now()

    async def crossed_checkpoint(self, run_id: str, next_step: int) -> bool:
        async with self.database.sessions() as session:
            return await session.scalar(select(ToolExecutionModel.call_id).where(
                ToolExecutionModel.run_id == run_id, ToolExecutionModel.step >= next_step,
                ToolExecutionModel.reconciled_at.is_(None),
            ).limit(1)) is not None

    async def has_uncertain_effect(self, run_id: str, reads: frozenset[str]) -> bool:
        async with self.database.sessions() as session:
            return await session.scalar(select(ToolExecutionModel.call_id).where(
                ToolExecutionModel.run_id == run_id, ToolExecutionModel.status == "uncertain",
                ToolExecutionModel.reconciled_at.is_(None), ToolExecutionModel.name.not_in(reads),
            ).limit(1)) is not None
