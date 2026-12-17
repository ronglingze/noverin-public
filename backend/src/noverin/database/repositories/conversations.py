from __future__ import annotations

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from ...util import dumps, loads
from ..models.execution import AutomationModel
from ..models.knowledge import DocumentModel
from ..models.workflow import PermissionRuleModel, TaskModel
from ..models.workspace import ConversationBoundaryModel, ConversationModel, MessageModel
from ..session import Database


def conversation_view(record: ConversationModel, count: int = 0) -> dict:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "title": record.title,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "message_count": count,
    }


class ConversationRepository:
    def __init__(self, database: Database):
        self.database = database

    async def list(self, project_id: str, limit: int) -> list[dict]:
        query = (
            select(ConversationModel, func.count(MessageModel.id))
            .outerjoin(MessageModel)
            .where(ConversationModel.project_id == project_id)
            .group_by(ConversationModel.id)
            .order_by(ConversationModel.updated_at.desc(), ConversationModel.id)
            .limit(limit)
        )
        async with self.database.sessions() as session:
            return [conversation_view(record, count) for record, count in await session.execute(query)]

    async def create(self, conversation_id: str, project_id: str, title: str, stamp: str) -> dict:
        record = ConversationModel(id=conversation_id, project_id=project_id, title=title, created_at=stamp, updated_at=stamp)
        async with self.database.sessions.begin() as session:
            session.add(record)
        return conversation_view(record)

    async def get(self, conversation_id: str) -> dict | None:
        async with self.database.sessions() as session:
            record = await session.get(ConversationModel, conversation_id)
            return conversation_view(record) if record else None

    async def messages(self, conversation_id: str, after: int) -> list[dict]:
        query = select(MessageModel).where(
            MessageModel.conversation_id == conversation_id, MessageModel.id > after,
        ).order_by(MessageModel.id)
        async with self.database.sessions() as session:
            return [
                {
                    "role": message.role, "content": message.content, "name": message.name,
                    "tool_call_id": message.tool_call_id, "tool_calls": loads(message.tool_calls_json, []),
                    "reasoning": message.reasoning,
                }
                for message in await session.scalars(query)
            ]

    async def context_boundary(self, conversation_id: str | None) -> int:
        if conversation_id is None:
            return 0
        async with self.database.sessions() as session:
            record = await session.get(ConversationBoundaryModel, conversation_id)
            return record.last_message_id if record else 0

    async def rename(self, conversation_id: str, title: str, stamp: str) -> None:
        async with self.database.sessions.begin() as session:
            await session.execute(update(ConversationModel).where(ConversationModel.id == conversation_id).values(
                title=title, updated_at=stamp,
            ))

    async def search(self, project_id: str, query: str, limit: int, *, for_agent: bool) -> list[dict]:
        project_filter = "AND c.project_id=? "
        title = "c.title"
        if for_agent:
            boundary = "(SELECT last_message_id FROM conversation_context_boundaries WHERE conversation_id=c.id)"
            project_filter += f"AND m.id>COALESCE({boundary},0) "
            title = f"CASE WHEN {boundary} IS NULL THEN c.title END AS title"
        if len(query) >= 3:
            source = "messages_fts JOIN messages AS m ON m.id=messages_fts.rowid"
            match = "messages_fts MATCH ?"
            pattern = '"' + query.replace('"', '""') + '"'
        else:
            source = "messages AS m"
            match = "m.content LIKE ? ESCAPE '\\'"
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
        async with self.database.engine.connect() as connection:
            result = await connection.exec_driver_sql(
                f"SELECT m.id AS message_id,m.conversation_id,{title},m.role,m.content,m.created_at "
                f"FROM {source} JOIN conversations AS c ON c.id=m.conversation_id "
                f"WHERE {match} AND m.role IN ('user','assistant') {project_filter}ORDER BY m.id DESC LIMIT ?",
                (pattern, project_id, limit),
            )
            return [{**row, "content": str(row["content"] or "")[:1_500]} for row in result.mappings()]

    async def search_history(self, conversation_id: str | None, after: int, query: str, limit: int) -> list[dict]:
        message = MessageModel
        rows = select(message.id, message.role, message.content, message.name, message.created_at).where(
            message.conversation_id == conversation_id, message.id > after, message.content.like(f"%{query}%"),
        ).order_by(message.id.desc()).limit(limit)
        async with self.database.sessions() as session:
            return [dict(row) for row in (await session.execute(rows)).mappings()]

    async def read_history(self, conversation_id: str | None, after: int, offset: int, limit: int) -> list[dict]:
        message = MessageModel
        rows = select(
            message.id, message.role, message.content, message.name, message.tool_call_id, message.reasoning, message.created_at,
        ).where(message.conversation_id == conversation_id, message.id > after).order_by(message.id).limit(limit).offset(offset)
        async with self.database.sessions() as session:
            return [dict(row) for row in (await session.execute(rows)).mappings()]

    async def move(self, transaction: AsyncConnection, cid: str, source: str, target: str, stamp: str) -> None:
        await transaction.execute(update(ConversationModel.__table__).where(ConversationModel.id == cid).values(
            project_id=target, updated_at=stamp,
        ))
        boundary = select(func.coalesce(func.max(MessageModel.id), 0)).where(MessageModel.conversation_id == cid).scalar_subquery()
        statement = sqlite_insert(ConversationBoundaryModel.__table__).values(conversation_id=cid, last_message_id=boundary)
        await transaction.execute(statement.on_conflict_do_update(
            index_elements=[ConversationBoundaryModel.conversation_id],
            set_={"last_message_id": statement.excluded.last_message_id},
        ))
        await transaction.execute(update(TaskModel.__table__).where(
            func.json_extract(TaskModel.data_json, "$.owner_conversation_id") == cid,
            func.json_extract(TaskModel.data_json, "$.project_id").is_(None),
        ).values(data_json=func.json_set(TaskModel.data_json, "$.project_id", source)))
        await self._detach_context(transaction, cid)

    async def delete(self, transaction: AsyncConnection, cid: str) -> None:
        await self._detach_context(transaction, cid)
        await transaction.execute(delete(ConversationModel.__table__).where(ConversationModel.id == cid))

    @staticmethod
    async def _detach_context(transaction: AsyncConnection, cid: str) -> None:
        # Existing automations keep their own project and get a fresh conversation at their next launch.
        await transaction.execute(update(AutomationModel.__table__).where(
            func.json_extract(AutomationModel.data_json, "$.conversation_id") == cid,
        ).values(data_json=func.json_set(AutomationModel.data_json, "$.conversation_id", None)))
        await transaction.execute(delete(PermissionRuleModel.__table__).where(
            PermissionRuleModel.scope == "conversation", PermissionRuleModel.scope_id == cid,
        ))
        await transaction.execute(delete(DocumentModel.__table__).where(DocumentModel.key == f"conversation_summary:{cid}"))

    @staticmethod
    async def insert(transaction: AsyncConnection, cid: str, project_id: str, title: str, stamp: str) -> None:
        await transaction.execute(insert(ConversationModel.__table__).values(
            id=cid, project_id=project_id, title=title, created_at=stamp, updated_at=stamp,
        ))

    @staticmethod
    async def project_for(transaction: AsyncConnection, conversation_id: str) -> str | None:
        result = await transaction.execute(select(ConversationModel.project_id).where(ConversationModel.id == conversation_id))
        return result.scalar_one_or_none()

    @staticmethod
    async def append_message(
        transaction: AsyncConnection, conversation_id: str, message: dict, stamp: str, auto_title: str | None,
    ) -> bool:
        cursor = await transaction.execute(insert(MessageModel.__table__).values(
            conversation_id=conversation_id, role=message["role"], content=message.get("content"),
            name=message.get("name"), tool_call_id=message.get("tool_call_id"),
            tool_calls_json=dumps(message.get("tool_calls", [])), reasoning=message.get("reasoning"), created_at=stamp,
        ))
        values = {"updated_at": stamp}
        if not auto_title:
            await transaction.execute(update(ConversationModel.__table__).where(ConversationModel.id == conversation_id).values(values))
            return False
        prior_turn = select(MessageModel.id).where(
            MessageModel.conversation_id == conversation_id, MessageModel.role == "user", MessageModel.id < cursor.lastrowid,
        ).exists()
        updated = await transaction.execute(update(ConversationModel.__table__).where(
            ConversationModel.id == conversation_id, ConversationModel.title == "新对话", ~prior_turn,
        ).values(title=auto_title, **values))
        if updated.rowcount:
            return True
        await transaction.execute(update(ConversationModel.__table__).where(ConversationModel.id == conversation_id).values(values))
        return False
