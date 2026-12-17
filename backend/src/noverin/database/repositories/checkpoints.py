from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from ...util import dumps, loads, now
from ..models.execution import CheckpointModel, RunModel
from ..session import Database


class CheckpointRepository:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _upsert(run_id: str, sequence: int, state: dict, stamp: str):
        statement = insert(CheckpointModel).values(
            run_id=run_id, sequence=sequence, data_json=dumps(state), created_at=stamp, updated_at=stamp,
        )
        return statement.on_conflict_do_update(
            index_elements=[CheckpointModel.run_id],
            set_={key: getattr(statement.excluded, key) for key in ("sequence", "data_json", "updated_at")},
        )

    async def save(self, run_id: str, sequence: int, state: dict, transaction: AsyncConnection | None = None) -> str:
        stamp = now()
        query = self._upsert(run_id, sequence, state, stamp)
        if transaction is None:
            async with self.database.sessions.begin() as session:
                await session.execute(query)
        else:
            await transaction.execute(query)
        return stamp

    async def get(self, run_id: str) -> dict | None:
        async with self.database.sessions() as session:
            row = (await session.execute(
                select(CheckpointModel, RunModel.conversation_id).join(RunModel, RunModel.id == CheckpointModel.run_id)
                .where(CheckpointModel.run_id == run_id)
            )).first()
            if row is None:
                return None
            item, conversation_id = row
            return {
                "run_id": item.run_id, "conversation_id": conversation_id, "sequence": item.sequence,
                "state": loads(item.data_json, {}), "created_at": item.created_at, "updated_at": item.updated_at,
            }
