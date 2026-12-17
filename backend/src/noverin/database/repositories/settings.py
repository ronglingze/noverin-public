from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from ...util import loads, uid
from ..models.knowledge import DocumentModel, SettingModel


class SettingsRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(self, project_id: str | None, conversation_id: str | None) -> dict:
        record = await self.session.scalar(select(SettingModel).where(
            SettingModel.project_id == project_id, SettingModel.conversation_id == conversation_id,
        ))
        return {"values": loads(record.values_json, {}), "version": record.version} if record else {"values": {}, "version": 0}

    async def replace(self, project_id: str | None, conversation_id: str | None, values: str) -> dict:
        record = await self.session.scalar(select(SettingModel).where(
            SettingModel.project_id == project_id, SettingModel.conversation_id == conversation_id,
        ))
        if record is None:
            record = SettingModel(id=uid(), project_id=project_id, conversation_id=conversation_id, version=0)
            self.session.add(record)
        record.values_json = values
        record.version += 1
        return {"values": loads(record.values_json, {}), "version": record.version}

    @staticmethod
    async def model_preferences(transaction: AsyncConnection) -> dict:
        result = await transaction.execute(
            select(DocumentModel.value_json).where(DocumentModel.key == "model_settings"),
        )
        return loads(result.scalar_one_or_none(), {})

    @staticmethod
    async def overrides(transaction: AsyncConnection, project_id: str | None, conversation_id: str | None) -> dict:
        result = await transaction.execute(
            select(SettingModel.values_json, SettingModel.version).where(
                SettingModel.project_id == project_id, SettingModel.conversation_id == conversation_id,
            ),
        )
        row = result.one_or_none()
        return {"values": loads(row.values_json, {}), "version": row.version} if row else {"values": {}, "version": 0}
