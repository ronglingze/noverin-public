from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, BinaryIO

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, event, select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from ..util import dumps, loads
from .models.knowledge import DocumentModel


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.host_lock: BinaryIO | None = None
        self.engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(path)), poolclass=NullPool)
        event.listen(self.engine.sync_engine, "connect", self._configure_connection)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    def knowledge_repository(self, kind: str, project_id: str | None):
        """Create a storage adapter without exposing ORM models to Harness."""
        from .models.knowledge import MemoryModel, WikiEntryModel
        from .repositories.knowledge import KnowledgeRepository

        models = {"memory": MemoryModel, "wiki": WikiEntryModel}
        return KnowledgeRepository(self, models[kind], project_id)

    def acquire_host_lock(self) -> None:
        if self.host_lock is not None:
            raise RuntimeError("Noverin Host is already running")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.with_suffix(".host.lock").open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeError(f"Another Noverin Host is using {self.path}") from exc
        self.host_lock = handle

    def release_host_lock(self) -> None:
        if self.host_lock is not None:
            self.host_lock.close()
            self.host_lock = None

    @staticmethod
    def _configure_connection(connection, _record) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        config = Config()
        config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))

        def upgrade(connection):
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

        async with self.engine.connect() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.commit()
            await connection.run_sync(upgrade)

    @asynccontextmanager
    async def write_session(self) -> AsyncIterator[AsyncSession]:
        """Acquire SQLite's write lock before reading rows that will be changed."""
        async with self.sessions.begin() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            yield session

    @asynccontextmanager
    async def write_transaction(self) -> AsyncIterator[AsyncConnection]:
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield connection

    async def set_json(self, key: str, value: Any, session: AsyncSession | None = None) -> None:
        if session is None:
            async with self.sessions.begin() as active:
                await self.set_json(key, value, active)
            return
        statement = insert(DocumentModel).values(key=key, value_json=dumps(value))
        await session.execute(statement.on_conflict_do_update(
            index_elements=[DocumentModel.key], set_={"value_json": statement.excluded.value_json},
        ))

    async def get_json(self, key: str, default: Any = None, session: AsyncSession | None = None) -> Any:
        if session is None:
            async with self.sessions() as active:
                return await self.get_json(key, default, active)
        value = await session.scalar(select(DocumentModel.value_json).where(DocumentModel.key == key))
        return loads(value, default) if value is not None else default
