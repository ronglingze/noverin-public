from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from noverin.config import Settings
from noverin.harness.tools.executor import ToolExecutor
from noverin.harness.tools.search import ToolSearch


def tool(name, description):
    return {"name": name, "description": description, "parameters": {"type": "object"}}


async def test_bm25_exact_names_and_chinese():
    search = ToolSearch()
    tools = [tool("evidence_search", "Search previous execution evidence"),
             tool("memory_search", "Search stored memories"),
             tool("mcp__demo__lookup", "查询历史订单")]
    ranked, mode = await search.rank("execution evidence", tools)
    assert mode == "bm25" and ranked[0] == "evidence_search"
    assert await search.rank("memory_search", tools) == (["memory_search"], "exact")
    assert await search.rank("历史订单", tools) == (["mcp__demo__lookup"], "bm25")
    assert await search.rank(" ", tools) == ([], "empty")


async def test_hybrid_finds_semantic_match_and_reuses_vectors():
    tools = [tool("lookup", "retrieve receipts"), tool("weather", "forecast")]

    async def embed(texts):
        return [[1.0, 0.0] if "receipt" in text or text == "purchase proof" else [0.0, 1.0]
                for text in texts]

    mock = AsyncMock(side_effect=embed)
    search = ToolSearch(mock)
    assert await search.rank("purchase proof", tools) == (["lookup"], "hybrid")
    assert mock.await_count == 2
    assert await search.rank("purchase proof", tools) == (["lookup"], "hybrid")
    assert mock.await_count == 3
    tools[0]["description"] = "forecast update"
    assert await search.rank("purchase proof", tools) == ([], "hybrid")
    assert mock.await_count == 5
    assert mock.await_args.args[0] == ["lookup forecast update"]


async def test_rrf_promotes_tool_matched_by_both_rankings():
    tools = [tool("a_lexical", "receipt receipt receipt"),
             tool("b_both", "receipt records"),
             tool("c_semantic", "purchase proof")]

    async def embed(texts):
        return [[0.0, 1.0] if text.startswith("a_lexical") else [1.0, 0.0] for text in texts]

    ranked, mode = await ToolSearch(embed).rank("receipt", tools)
    assert mode == "hybrid"
    assert ranked[0] == "b_both"
    assert set(ranked) == {"a_lexical", "b_both", "c_semantic"}


@pytest.mark.parametrize("vectors", [[], [[float("nan"), 0.0]], [[0.0, 0.0]], [[1.0]]])
async def test_invalid_embeddings_fall_back_to_bm25(vectors):
    mock = AsyncMock(side_effect=[[[1.0, 0.0]], vectors])
    ranked, mode = await ToolSearch(mock).rank("receipt", [tool("lookup", "retrieve receipt")])
    assert ranked == ["lookup"] and mode == "bm25_fallback"


async def test_timeout_and_sensitive_query_fall_back_without_sending_secret():
    mock = AsyncMock(side_effect=TimeoutError())
    search = ToolSearch(mock)
    tools = [tool("lookup", "retrieve receipt")]
    assert await search.rank("receipt", tools) == (["lookup"], "bm25_fallback")
    mock.reset_mock()
    assert await search.rank("receipt password=1234567890", tools) == (["lookup"], "bm25_fallback")
    mock.assert_not_awaited()


async def test_catalog_changes_during_embedding_and_plan_mode_are_filtered(tmp_path):
    mcp = Mock()
    external = {"function": tool("mcp__demo__lookup", "retrieve receipt")}
    mcp.tool_definitions.return_value = [external]

    async def embed(texts):
        mcp.tool_definitions.return_value = []
        return [[1.0, 0.0] for _ in texts]

    executor = ToolExecutor(replace(Settings(), workspace_dir=tmp_path, memory_enabled=False),
                            AsyncMock(), AsyncMock(), mcp, Mock(), embed=embed)
    result = await executor.activate_tools("retrieve receipt", "normal")
    assert "mcp__demo__lookup" not in result["activated"]
    assert "mcp__demo__lookup" not in executor.activated_tools
    assert not any(name.startswith(("memory_", "wiki_", "core_memory_"))
                   for name in executor.activated_tools)
    assert "execute_code" not in (await executor.activate_tools("execute_code", "plan"))["activated"]
    assert "execute_code" not in {item["function"]["name"] for item in executor.tool_definitions("plan")[0]}
