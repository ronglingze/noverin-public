from alembic import context
from sqlalchemy import URL, create_engine

from noverin.config import Settings
from noverin.database import models  # noqa: F401
from noverin.database.base import Base


_FTS_TABLES = {"messages_fts", "messages_fts_data", "messages_fts_idx", "messages_fts_docsize", "messages_fts_config"}


def include_name(name, type_, _parent_names):
    # FTS virtual and shadow tables are changed only by explicit migration DDL.
    return type_ != "table" or name not in _FTS_TABLES


def migrate(connection):
    # The explicit transaction keeps revision bookkeeping and SQLite DDL atomic.
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        context.configure(connection=connection, target_metadata=Base.metadata, include_name=include_name)
        with context.begin_transaction():
            context.run_migrations()
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


if context.is_offline_mode():
    context.configure(dialect_name="sqlite", target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    supplied = context.config.attributes.get("connection")
    if supplied is not None:
        migrate(supplied)
    else:
        path = Settings().database
        path.parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(URL.create("sqlite", database=str(path)))
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.exec_driver_sql("PRAGMA busy_timeout=5000")
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            connection.commit()
            migrate(connection)
        engine.dispose()
