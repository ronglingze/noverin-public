import asyncio
from functools import wraps
from uuid import UUID

import pytest

from noverin.harness.memory.wiki import WikiService
from noverin.application.projects import ProjectService
from noverin.database.session import Database


def async_test(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return run


def test_second_host_cannot_acquire_same_database(tmp_path):
    path = tmp_path / "noverin.db"
    first, second = Database(path), Database(path)
    first.acquire_host_lock()
    try:
        with pytest.raises(RuntimeError, match="Another Noverin Host"):
            second.acquire_host_lock()
    finally:
        first.release_host_lock()
    second.acquire_host_lock()
    second.release_host_lock()


@async_test
async def test_project_paths_are_unique_and_identity_survives_relocation(tmp_path):
    database = Database(tmp_path / "app.db")
    await database.initialize()
    projects = ProjectService(database)
    first, second, moved = (tmp_path / name for name in ("first", "second", "moved"))
    for directory in (first, second, moved):
        directory.mkdir()
    a = await projects.create("A", first)
    b = await projects.create("B", second)
    assert UUID(a["id"]) != UUID(b["id"])
    with pytest.raises(ValueError, match="already bound"):
        await projects.create("Duplicate", first / ".")
    alias = tmp_path / "alias"
    alias.symlink_to(first, target_is_directory=True)
    with pytest.raises(ValueError, match="already bound"):
        await projects.create("Alias", alias)
    case_alias = first.with_name(first.name.upper())
    if case_alias.exists() and case_alias.samefile(first):
        with pytest.raises(ValueError, match="already bound"):
            await projects.create("Case alias", case_alias)
    updated = await projects.update(a["id"], name="Renamed", workspace=moved)
    assert updated["id"] == a["id"]
    assert updated["workspace"] == str(moved.resolve())
    assert (await projects.get(b["id"]))["workspace"] == str(second.resolve())
    with pytest.raises(ValueError, match="already bound"):
        await projects.update(a["id"], workspace=second)
    assert (await projects.get(a["id"]))["workspace"] == str(moved.resolve())


@async_test
async def test_concurrent_project_creation_cannot_bind_same_workspace(tmp_path):
    database = Database(tmp_path / "app.db")
    await database.initialize()
    projects = ProjectService(database)
    results = await asyncio.gather(
        projects.create("A", tmp_path), projects.create("B", tmp_path), return_exceptions=True
    )
    assert sum(isinstance(value, dict) for value in results) == 1
    assert sum(isinstance(value, ValueError) for value in results) == 1
    await database.initialize()
    assert len(await projects.list()) == 1


@pytest.mark.asyncio
async def test_initial_revision_constraints_and_reopen(tmp_path):
    from pathlib import Path

    from alembic.script import ScriptDirectory
    from sqlalchemy.exc import IntegrityError

    from noverin.database import migrations
    from noverin.database.base import Base

    path = tmp_path / "noverin.db"
    database = Database(path)
    await database.initialize()
    project = await ProjectService(database).ensure_default(tmp_path)
    async with database.write_transaction() as transaction:
        await transaction.exec_driver_sql(
            "INSERT INTO conversations(id,title,created_at,updated_at,project_id) VALUES(?,?,?,?,?)",
            ("c1", "One", "1", "1", project["id"]),
        )
        await transaction.exec_driver_sql(
            "INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)",
            ("c1", "user", "sqlite tokenizer", "1"),
        )
    reopened = Database(path)
    await reopened.initialize()
    async with reopened.engine.connect() as connection:
        head = ScriptDirectory(str(Path(migrations.__file__).parent)).get_current_head()
        assert (await connection.exec_driver_sql("SELECT version_num FROM alembic_version")).scalar_one() == head
        assert (await connection.exec_driver_sql("PRAGMA integrity_check")).scalar_one() == "ok"
        names = (await connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")).scalars()
        assert set(Base.metadata.tables) <= set(names)
        match = await connection.exec_driver_sql("SELECT content FROM messages_fts WHERE messages_fts MATCH ?", ('"tokenizer"',))
        assert match.scalar_one() == "sqlite tokenizer"
    with pytest.raises(IntegrityError):
        async with reopened.engine.begin() as connection:
            await connection.exec_driver_sql(
                "INSERT INTO conversations(id,title,created_at,updated_at,project_id) VALUES(?,?,?,?,?)",
                ("orphan", "One", "1", "1", "missing-project"),
            )
    async with reopened.engine.connect() as connection:
        await connection.exec_driver_sql("UPDATE messages SET content='updated syntax'")
    async with reopened.engine.begin() as connection:
        assert (await connection.exec_driver_sql("SELECT content FROM messages")).scalar_one() == "sqlite tokenizer"
        await connection.exec_driver_sql("DELETE FROM conversations WHERE id='c1'")
        match = await connection.exec_driver_sql("SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", ('"tokenizer"',))
        assert match.all() == []
    assert await ProjectService(reopened).ensure_default(tmp_path) == project


@async_test
async def test_project_wiki_isolation_and_workspace_move(tmp_path):
    database = Database(tmp_path / "app.db")
    await database.initialize()
    a_dir, b_dir, moved = (tmp_path / name for name in ("a", "b", "moved"))
    for directory in (a_dir, b_dir, moved):
        directory.mkdir()
    projects = ProjectService(database)
    a = await projects.ensure_default(a_dir)
    b = await projects.create("B", b_dir)
    a_wiki = WikiService(database, a_dir, project_id=a["id"])
    b_wiki = WikiService(database, b_dir, project_id=b["id"])
    entry = await a_wiki.propose(title="Architecture", summary="Summary", content="Details", source_type="manual", source_ref="author", applicability="project")
    checks = dict.fromkeys(("relevance", "source", "applicability", "sensitive_information", "prompt_injection"), True)
    await a_wiki.approve(entry["id"], reviewer="tester", checks=checks)
    assert len(await a_wiki.search("Architecture")) == 1
    assert await b_wiki.list() == []
    assert await b_wiki.search("Architecture") == []
    with pytest.raises(KeyError):
        await b_wiki.get(entry["id"])
    await projects.update(a["id"], workspace=moved)
    relocated = WikiService(database, moved, project_id=a["id"])
    assert (await relocated.get(entry["id"]))["title"] == "Architecture"
