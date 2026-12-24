"""Memory retrieval, trajectory learning and review boundaries on real SQLite storage."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from noverin.application.knowledge import KnowledgeService
from noverin.application.projects import ProjectService
from noverin.config import Settings
from noverin.database.repositories.events import RunEventRepository
from noverin.database.repositories.runs import RunRepository
from noverin.database.repositories.skill_learning import SkillLearningRepository
from noverin.database.session import Database
from noverin.harness.memory.learning import MemoryLearner, trajectory
from noverin.harness.memory.retrieval import KnowledgeRetriever, MemoryPolicy, fuse
from noverin.harness.memory.service import MemoryService
from noverin.harness.memory.wiki import WikiService
from noverin.util import dumps, now

CHECKS = dict.fromkeys(("relevance", "source", "applicability", "sensitive_information", "prompt_injection"), True)


@pytest.fixture
async def store(tmp_path):
    db = Database(tmp_path / "memory.db")
    await db.initialize()
    projects = ProjectService(db)
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    a = await projects.ensure_default(a_dir)
    b = await projects.create("B", b_dir)
    try:
        yield db, a["id"], b["id"], a_dir
    finally:
        await db.engine.dispose()


async def approved(memory, title, content):
    item = await memory.create(title=title, summary=title, content=content)
    await memory.approve(item["id"], reviewer="test", checks=CHECKS)
    return item


async def test_scoped_fts_tracks_review_and_revision(store):
    db, a, b, workspace = store
    memory = MemoryService(db, project_id=a)
    other = MemoryService(db, project_id=b)
    draft = await memory.create(title="部署流程", summary="核对部署渠道", content="使用蓝绿部署")
    assert await memory.repository.search("怎样核对部署渠道") == []
    await memory.approve(draft["id"], reviewer="test", checks=CHECKS)
    assert [row["id"] for row in await memory.repository.search("部署")] == [draft["id"]]
    assert [row["id"] for row in await memory.repository.search("怎样核对部署渠道")] == [draft["id"]]
    assert await other.repository.search("部署") == []
    revised = await memory.update(draft["id"], title="Deployment", summary="Docker build", content="Revised process")
    assert await memory.repository.search("Docker") == []
    await memory.approve(revised["id"], reviewer="test", checks=CHECKS)
    assert await memory.repository.search("部署") == []
    assert [row["id"] for row in await memory.repository.search("Docker")] == [revised["id"]]
    await memory.quarantine(revised["id"], "Outdated")
    assert await memory.repository.search("Docker") == []
    wiki = WikiService(db, workspace, project_id=a)
    page = await wiki.propose(title="部署说明", summary="核对部署渠道", content="说明",
                              source_type="manual", source_ref="fixture", applicability="project")
    await wiki.approve(page["id"], reviewer="test", checks=CHECKS)
    assert [row["id"] for row in await wiki.search("怎样核对部署渠道")] == [page["id"]]


async def test_semantic_cache_and_lexical_fallback(store):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    target = await approved(memory, "Workflow", "Reliable workflow")
    await approved(memory, "Unrelated", "Garden flowers")
    calls = []

    async def embed(texts):
        calls.append(texts)
        return [[1.0, 0.0] if "orchestrate" in text.lower() or "workflow" in text.lower()
                else [0.0, 1.0] for text in texts]

    retriever = KnowledgeRetriever(db, embed, "test")
    policy = MemoryPolicy(top_k=1)
    hits, mode = await retriever.search(memory.repository, "orchestrate", scope=a, policy=policy)
    assert mode == "hybrid" and [item["id"] for item in hits] == [target["id"]]
    assert len(calls) == 2
    hits, _ = await retriever.search(memory.repository, "orchestrate", scope=a, policy=policy)
    assert hits[0]["id"] == target["id"] and len(calls) == 3  # query only; record vectors reused
    retriever.embed = AsyncMock(side_effect=TimeoutError())
    hits, mode = await retriever.search(memory.repository, "Workflow", scope=a, policy=policy)
    assert mode == "lexical_fallback" and hits[0]["id"] == target["id"]
    assert fuse(["a", "b"], ["b", "c"])[0] == "b"


async def test_context_topk_budget_and_scope(store):
    db, a, b, workspace = store
    target = await approved(MemoryService(db, project_id=a), "Workflow", "Valid workflow")
    await approved(MemoryService(db, project_id=b), "Workflow", "Private workflow")
    await approved(MemoryService(db, project_id=a), "Plants", "Unrelated plants")
    user = MemoryService(db, project_id="user")
    service = KnowledgeService(db, user, AsyncMock(),
        replace(Settings(), memory_embedding_model="", memory_embedding_base_url=""))
    wiki = WikiService(db, workspace, project_id=a)
    context, stats = await service.context_knowledge(a, wiki, "Workflow",
        MemoryPolicy(retrieval="lexical", tokens=100, top_k=1), len)
    assert stats["memory_ids"] == [target["id"]]
    assert stats["tokens"] <= 100
    assert "Plants" not in str(context) and "Private" not in str(context)
    context, stats = await service.context_knowledge(a, wiki, "Workflow", MemoryPolicy(enabled=False), len)
    assert not any(context.values()) and stats["tokens"] == 0


async def new_run(db, project, run_id, status, success, output, *, tool="exec_command", outcome=None):
    stamp = now()
    run = {"id": run_id, "project_id": project, "conversation_id": None, "status": status,
           "user_message": "Fix Python environment", "created_at": stamp, "updated_at": stamp,
           "mode": "normal", "config_json": "{}"}
    async with db.write_transaction() as tx:
        await RunRepository.insert(tx, run)
        event = await RunEventRepository(db).append(tx, run, "tool_result",
            {"step": 1, "tool_result": {"tool_name": tool, "tool_call_id": run_id,
             "success": success, "output": output, "outcome": outcome}}, validate=lambda value: value)
    return run, event


def extraction(ref, content, kind="episodic"):
    return dumps({"memories": [{"kind": kind, "title": "Python environment",
        "summary": "Check Python interpreter", "content": content,
        "applicability": "Python projects", "refs": [ref]}]})


async def test_trajectory_two_stage_review_and_provenance(store):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    learner = MemoryLearner(memory)
    first, failed = await new_run(db, a, "r1", "failed", False, "Wrong interpreter")
    second, verified = await new_run(db, a, "r2", "completed", True, "Interpreter verified")
    extract = AsyncMock(return_value=extraction(failed["event_id"], "Wrong interpreter caused failure."))
    draft, = await learner.learn(run=first, final_text="", events=[failed], policy=MemoryPolicy(), extract=extract)
    assert draft["memory_kind"] == "episodic" and draft["status"] == "candidate"
    assert failed["event_id"] in extract.await_args.args[0]
    assert await memory.active() == []
    assert await learner.learn(run=first, final_text="", events=[failed], policy=MemoryPolicy(), extract=extract) == []
    assert extract.await_count == 1
    consolidate = AsyncMock(return_value=dumps({"action": "revise", "target_id": draft["id"],
        "title": "Python environment", "summary": "Check Python interpreter",
        "content": "Wrong interpreter caused failure; verify the active interpreter before retrying."}))
    revised, = await learner.learn(run=second, final_text="Done", events=[verified], policy=MemoryPolicy(),
        extract=AsyncMock(return_value=extraction(verified["event_id"], "Verify active interpreter before retrying.")),
        consolidate=consolidate)
    assert revised["id"] == draft["id"]
    assert set(revised["source_run_ids"]) == {"r1", "r2"}
    assert {ref["event_id"] for ref in revised["source_events"]} == {failed["event_id"], verified["event_id"]}
    assert await memory.repository.search("interpreter") == []
    await memory.approve(revised["id"], reviewer="test", checks=CHECKS)
    assert (await memory.repository.search("interpreter"))[0]["id"] == revised["id"]


async def test_invalid_evidence_and_pending_stage_resume(store):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    learner = MemoryLearner(memory)
    run, event = await new_run(db, a, "r3", "failed", False, "Wrong interpreter")
    await learner.learn(run=run, final_text="", events=[event], policy=MemoryPolicy(),
        extract=AsyncMock(return_value=extraction("invented", "Invalid evidence")))
    assert await memory.active() == [] and (await memory.list())["candidates"] == []
    first_run, first_event = await new_run(db, a, "r4", "failed", False, "Failure")
    prior, = await learner.learn(run=first_run,
        final_text="", events=[first_event], policy=MemoryPolicy(),
        extract=AsyncMock(return_value=extraction(first_event["event_id"], "First experience")))
    next_run, evidence = await new_run(db, a, "r5", "completed", True, "Fixed")
    extract = AsyncMock(return_value=extraction(evidence["event_id"], "Second experience"))
    with pytest.raises(TimeoutError):
        await learner.learn(run=next_run, final_text="", events=[evidence], policy=MemoryPolicy(),
            extract=extract, consolidate=AsyncMock(side_effect=TimeoutError()))
    assert [item["id"] for item in await RunRepository(db).pending_memory_learning()] == ["r5"]
    result = await learner.learn(run=next_run, final_text="", events=[evidence], policy=MemoryPolicy(),
        extract=extract, consolidate=AsyncMock(return_value=dumps({"action": "add"})))
    assert result and extract.await_count == 1
    assert await RunRepository(db).pending_memory_learning() == []
    assert prior["status"] == "candidate"


def test_trace_does_not_include_model_requests_or_secrets():
    synthetic_secret = 'fixture-' + 'redaction-sentinel'
    rows = trajectory([
        {"event_id": "req", "type": "model_request", "request": {"messages": ["system prompt"]}},
        {"event_id": "out", "type": "tool_result", "tool_result": {"tool_name": "exec_command",
         "success": False, "output": "api_key=" + synthetic_secret}},
    ], 1000)
    assert [row["event_id"] for row in rows] == ["out"]
    assert synthetic_secret not in str(rows)


@pytest.mark.parametrize(("mode", "kind", "core", "review_required", "success", "expected"), [
    ("manual", "episodic", None, False, False, "candidate"),
    ("selective", "episodic", None, False, False, "candidate"),
    ("automatic", "episodic", None, False, False, "candidate"),
    ("selective", "semantic", None, False, True, "active"),
    ("selective", "semantic", None, False, False, "candidate"),
    ("selective", "semantic", "interpreter", False, True, "candidate"),
    ("selective", "episodic", None, True, True, "candidate"),
    ("automatic", "semantic", "interpreter", False, True, "active"),
])
async def test_review_policy(store, mode, kind, core, review_required, success, expected):
    db, a, b, _ = store
    memory = MemoryService(db, project_id=a)
    run, event = await new_run(db, a, "policy-run", "completed" if success else "failed", success, "Interpreter evidence")
    payload = {"memories": [{"kind": kind, "title": "Interpreter", "summary": "Python interpreter",
        "content": "Check the active Python interpreter.", "applicability": "Python projects",
        "core_key": core, "review_required": review_required,
        "refs": [event["event_id"], "user"] if core else [event["event_id"]]}]}
    item, = await MemoryLearner(memory).learn(run=run, final_text="", events=[event],
        policy=MemoryPolicy(review_mode=mode), extract=AsyncMock(return_value=dumps(payload)))
    assert item["status"] == expected
    hits = await memory.repository.search("interpreter")
    assert bool(hits) == (expected == "active")
    assert await MemoryService(db, project_id=b).repository.search("interpreter") == []
    if expected == "active":
        assert item["review"]["method"] == "automatic"
        assert item["review"]["factual_verification"] is False
        await memory.quarantine(item["id"], "User correction")
        assert await memory.repository.search("interpreter") == []


async def test_selective_protects_human_reviewed_revision(store):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    original = await approved(memory, "Python environment", "Use the approved interpreter.")
    run, event = await new_run(db, a, "revision", "completed", True, "Alternative interpreter")
    payload = {"memories": [{"kind": "semantic", "title": "Python environment",
        "summary": "Check Python interpreter", "content": "Alternative interpreter",
        "applicability": "Python projects", "review_required": False, "refs": [event["event_id"]]}]}
    decision = {"action": "revise", "target_id": original["id"], "title": "Python environment",
        "summary": "Check Python interpreter", "content": "Use the alternative interpreter.",
        "review_required": False}
    item, = await MemoryLearner(memory).learn(run=run, final_text="", events=[event],
        policy=MemoryPolicy(), extract=AsyncMock(return_value=dumps(payload)),
        consolidate=AsyncMock(return_value=dumps(decision)))
    assert item["status"] == "candidate"
    assert item["auto_review"]["reason"] == "human_reviewed_version"
    assert (await memory.get(original["id"], touch=False))["status"] == "active"


def auto_episode(content, *events):
    return AsyncMock(return_value=dumps({"memories": [{"kind": "episodic", "title": "Python environment",
        "summary": "Check interpreter", "content": content, "applicability": "Python projects",
        "review_required": False, "refs": [event["event_id"] for event in events]}]}))


@pytest.mark.parametrize(("step", "tool", "outcome", "expected"), [
    (1, "exec_command", None, "candidate"),
    (2, "read", None, "candidate"),
    (2, "exec_command", "uncertain", "candidate"),
    (2, "exec_command", None, "active"),
])
async def test_episode_needs_later_success_from_same_tool(store, step, tool, outcome, expected):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    run, failed = await new_run(db, a, "episode", "completed", False, "Wrong interpreter", outcome=outcome)
    async with db.write_transaction() as tx:
        verified = await RunEventRepository(db).append(tx, run, "tool_result",
            {"step": step, "tool_result": {"tool_name": tool, "tool_call_id": "verify",
             "success": True, "output": "Interpreter verified"}}, validate=lambda value: value)
    # The model's citation order is deliberately different from the trace.
    item, = await MemoryLearner(memory).learn(
        run=run, final_text="Done", events=[failed, verified], policy=MemoryPolicy(review_mode="automatic"),
        extract=auto_episode("Verify interpreter", verified, failed),
    )
    assert item["status"] == expected
    assert bool(await memory.repository.search("interpreter")) == (expected == "active")
    if outcome:
        assert item["auto_review"]["reason"] == "uncertain_tool_outcome"


@pytest.mark.parametrize(("tool", "expected"), [("exec_command", "active"), ("read", "candidate")])
async def test_cross_run_candidate_needs_current_success_from_same_tool(store, tool, expected):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    learner = MemoryLearner(memory)
    run, failed = await new_run(db, a, "failed", "failed", False, "Wrong interpreter")
    draft, = await learner.learn(run=run, final_text="", events=[failed], policy=MemoryPolicy(),
        extract=auto_episode("Verify interpreter", failed))
    assert draft["status"] == "candidate"
    assert draft["auto_review"]["reason"] == "insufficient_current_evidence"
    run2, verified = await new_run(db, a, "followup", "completed", True, "Interpreter verified", tool=tool)
    revised, = await learner.learn(run=run2, final_text="Done", events=[verified], policy=MemoryPolicy(),
        extract=auto_episode("Verify interpreter", verified))
    assert revised["id"] == draft["id"] and revised["status"] == expected
    assert set(revised["source_run_ids"]) == {"failed", "followup"}
    assert bool(await memory.repository.search("interpreter")) == (expected == "active")


async def test_automatic_revision_keeps_lineage(store):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    learner = MemoryLearner(memory)
    run, event = await new_run(db, a, "auto1", "completed", True, "Interpreter located")
    first, = await learner.learn(run=run, final_text="", events=[event], policy=MemoryPolicy(),
        extract=auto_episode("Locate interpreter", event))
    assert first["status"] == "active"
    run2, event2 = await new_run(db, a, "auto2", "completed", True, "Interpreter verified")
    second, = await learner.learn(run=run2, final_text="", events=[event2], policy=MemoryPolicy(),
        extract=auto_episode("Verify interpreter", event2),
        consolidate=AsyncMock(return_value=dumps({"action": "revise", "target_id": first["id"],
            "title": "Python environment", "summary": "Check interpreter",
            "content": "Verify interpreter before retrying.", "review_required": False})))
    assert second["status"] == "active" and second["supersedes_id"] == first["id"]
    assert (await memory.get(first["id"], touch=False))["status"] == "superseded"
    assert set(second["source_run_ids"]) == {"auto1", "auto2"}


@pytest.mark.parametrize("name", ["memory_read", "wiki_read", "history_read", "session_search",
                                 "evidence_read", "skill_read", "task_get", "tool_search", "time_now"])
def test_retrieval_and_bookkeeping_are_not_new_evidence(name):
    events = [
        {"event_id": "call", "type": "tool_call", "tool_call": {"id": "1", "name": name, "arguments": {}}},
        {"event_id": "result", "type": "tool_result", "tool_result": {
            "tool_name": name, "tool_call_id": "1", "success": True, "output": "historical information"}},
    ]
    assert trajectory(events, 1000) == []


async def test_historical_evidence_cannot_auto_activate(store):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    run, event = await new_run(db, a, "historical", "completed", True, "Historical content")
    # Use a real persisted event, but change its type of tool to historical retrieval.
    event["tool_result"]["tool_name"] = "history_read"
    async with db.write_transaction() as tx:
        await tx.exec_driver_sql("UPDATE events SET data_json=? WHERE id=?", (dumps(event), event["event_id"]))
    # A candidate cannot bypass the review gate even if it references a valid historical event.
    async with db.write_session() as session:
        candidate = await memory.create(title="Historical claim", summary="Prior claim",
            content="A previous answer says this.", applicability="project", memory_kind="episodic",
            source_type="run", source_ref=run["id"], source_run_ids=[run["id"]],
            source_events=[{"run_id": run["id"], "event_id": event["event_id"]}],
            reason="trajectory_extraction", session=session)
        item = await memory.auto_review(candidate, mode="selective", review_required=False, session=session)
    assert item["status"] == "candidate"
    assert item["auto_review"]["reason"] == "insufficient_current_evidence"


@pytest.mark.parametrize("disabled_flag", ["memory_enabled", "memory_skill_learning"])
async def test_disabled_skill_runs_do_not_fill_startup_batch(store, disabled_flag):
    db, a, _, _ = store
    await new_run(db, a, "disabled", "completed", True, "done")
    await new_run(db, a, "eligible", "completed", True, "done")
    async with db.write_transaction() as tx:
        await tx.exec_driver_sql("UPDATE runs SET config_json=? WHERE id=?",
            (dumps({disabled_flag: False}), "disabled"))
    rows = await SkillLearningRepository(db).unprocessed_runs(1)
    assert [row["id"] for row in rows] == ["eligible"]


@pytest.mark.parametrize("invalid", [[[1.0]], [[float("nan"), 0.0]], []])
async def test_invalid_document_embeddings_fall_back_to_lexical_search(store, invalid):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    target = await approved(memory, "Workflow", "Reliable workflow")
    embed = AsyncMock(side_effect=[[[1.0, 0.0]], invalid])
    retriever = KnowledgeRetriever(db, embed, "invalid")
    hits, mode = await retriever.search(memory.repository, "Workflow", scope=a, policy=MemoryPolicy())
    assert mode == "lexical_fallback"
    assert [item["id"] for item in hits] == [target["id"]]


async def test_semantic_retrieval_is_scoped_and_rechecks_quarantined_memory(store):
    db, a, b, _ = store
    memory = MemoryService(db, project_id=a)
    target = await approved(memory, "Workflow", "Public project procedure")
    await approved(MemoryService(db, project_id=b), "Workflow", "Other project procedure")
    await memory.create(title="Workflow draft", summary="Unreviewed procedure", content="Pending review")
    embedded = []

    async def embed(texts):
        embedded.extend(texts)
        if any("Public project procedure" in text for text in texts):
            await memory.quarantine(target["id"], "Retracted during retrieval")
        return [[1.0, 0.0] for _ in texts]

    retriever = KnowledgeRetriever(db, embed, "scope-check")
    hits, mode = await retriever.search(memory.repository, "Workflow", scope=a, policy=MemoryPolicy())
    assert mode == "hybrid" and hits == []
    assert any("Public project procedure" in text for text in embedded)
    assert not any("Other project procedure" in text or "Pending review" in text for text in embedded)


async def test_vector_cache_is_invalidated_when_embedding_namespace_changes(store):
    db, a, _, _ = store
    memory = MemoryService(db, project_id=a)
    target = await approved(memory, "Workflow", "Reliable workflow")
    policy = MemoryPolicy(top_k=1)
    embed = AsyncMock(return_value=[[1.0, 0.0]])
    retriever = KnowledgeRetriever(db, embed, "model-v1")
    hits, mode = await retriever.search(memory.repository, "Workflow", scope=a, policy=policy)
    assert mode == "hybrid" and hits[0]["id"] == target["id"]
    assert embed.await_count == 2

    replacement = AsyncMock(return_value=[[0.0, 1.0, 0.0]])
    retriever = KnowledgeRetriever(db, replacement, "model-v2")
    hits, mode = await retriever.search(memory.repository, "Workflow", scope=a, policy=policy)
    assert mode == "hybrid" and hits[0]["id"] == target["id"]
    assert replacement.await_count == 2
    cache = await db.get_json(f"memory_vectors:{a}", {})
    assert cache["namespace"] == "model-v2"
    assert cache["vectors"][target["id"]]["vector"] == [0.0, 1.0, 0.0]
