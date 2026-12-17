from sqlalchemy import delete, select

from ...util import dumps, loads
from ..models.execution import EvidenceModel, RunModel
from ..session import Database


class EvidenceRepository:
    def __init__(self, database: Database):
        self.database = database

    async def save(self, item: dict, retain: int) -> None:
        async with self.database.write_session() as session:
            session.add(EvidenceModel(
                id=item["id"], run_id=item["run_id"], kind=item["kind"],
                data_json=dumps(item), created_at=item["created_at"],
            ))
            await session.flush()
            expired = select(EvidenceModel.id).order_by(EvidenceModel.created_at.desc(), EvidenceModel.id).offset(retain)
            await session.execute(delete(EvidenceModel).where(EvidenceModel.id.in_(expired)))

    async def get(self, evidence_id: str) -> dict | None:
        async with self.database.sessions() as session:
            row = await session.get(EvidenceModel, evidence_id)
            return loads(row.data_json, {}) if row else None

    async def search(self, *, run_id: str | None, kind: str | None, project_id: str | None) -> list[dict]:
        query = select(EvidenceModel.data_json)
        if project_id:
            query = query.join(RunModel).where(RunModel.project_id == project_id)
        if run_id:
            query = query.where(EvidenceModel.run_id == run_id)
        if kind:
            query = query.where(EvidenceModel.kind == kind)
        query = query.order_by(EvidenceModel.created_at.desc(), EvidenceModel.id)
        async with self.database.sessions() as session:
            return [loads(payload, {}) for payload in await session.scalars(query)]
