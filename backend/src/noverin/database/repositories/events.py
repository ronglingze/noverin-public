from collections.abc import Callable

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from ...util import EVENT_VERSION, dumps, loads, now, uid
from ..models.execution import RunEventModel
from ..session import Database


class RunEventRepository:
    def __init__(self, database: Database):
        self.database = database

    async def append(
        self, transaction: AsyncConnection, run: dict, kind: str, data: dict, *, validate: Callable[[dict], dict],
    ) -> dict:
        sequence = await transaction.scalar(
            select(func.coalesce(func.max(RunEventModel.sequence), 0) + 1).where(
                RunEventModel.run_id == run["id"],
            )
        )
        event = validate({
            **data, "event_id": uid(), "sequence": sequence, "type": kind, "event_time": now(),
            "run_id": run["id"], "conversation_id": run["conversation_id"],
            "project_id": run["project_id"], "version": EVENT_VERSION,
        })
        await transaction.execute(insert(RunEventModel.__table__).values(
            id=event["event_id"], run_id=run["id"], sequence=sequence, type=kind,
            event_time=event["event_time"], data_json=dumps(event),
        ))
        return event

    async def replay(self, run_id: str, after: int = 0, limit: int | None = None) -> list[dict]:
        async with self.database.sessions() as session:
            query = select(RunEventModel.data_json).where(
                RunEventModel.run_id == run_id, RunEventModel.sequence > after,
            ).order_by(RunEventModel.sequence).limit(limit)
            return [loads(payload, {}) for payload in await session.scalars(query)]
