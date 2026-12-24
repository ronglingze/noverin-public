"""Measure macro Recall@k on a labeled corpus using Noverin's local SQLite retriever.

From an editable backend checkout run: python -m noverin.evals.memory_recall
Records represent already reviewed memories. This isolates retrieval from model
extraction, approval and downstream task execution. No provider is contacted.
"""

import argparse
import asyncio
import json
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from ..database.models.workspace import ProjectModel
from ..database.session import Database
from ..harness.memory.retrieval import KnowledgeRetriever, MemoryPolicy

DEFAULT_SUITE = Path(__file__).resolve().parents[3] / "evaluation/suites/memory_recall.json"
CUTOFFS = (1, 3, 5)


def _ids(rows: list[dict], fields: tuple[str, ...]) -> set[str]:
    ids: set[str] = set()
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty list of records or cases")
    for row in rows:
        if not isinstance(row, dict) or any(
            not isinstance(row.get(key), str) or not row[key].strip() for key in ("id", *fields)
        ):
            raise ValueError(f"Expected nonempty id and {fields}")
        if row["id"] in ids:
            raise ValueError(f"Duplicate id: {row['id']}")
        ids.add(row["id"])
    return ids


def load_suite(path: Path = DEFAULT_SUITE) -> dict:
    suite = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(suite, dict) or suite.get("suite") != "memory_recall":
        raise ValueError("Expected a memory_recall suite")
    record_ids = _ids(suite.get("records"), ("title", "summary", "content", "source"))
    _ids(suite.get("cases"), ("query",))
    for case in suite["cases"]:
        ids = case.get("relevant")
        if (not isinstance(ids, list) or not ids
                or any(not isinstance(key, str) or key not in record_ids for key in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError(f"Expected unique, known relevant IDs for {case['id']}")
    return suite


def score_case(case: dict, ranked: list[str]) -> dict:
    relevant = set(case["relevant"])
    scores = {f"recall@{k}": len(relevant.intersection(ranked[:k])) / len(relevant) for k in CUTOFFS}
    return {**case, "ranked": ranked, **scores, "missing": sorted(relevant.difference(ranked[:max(CUTOFFS)]))}


async def evaluate(path: Path = DEFAULT_SUITE) -> dict:
    suite = load_suite(path)
    results = []
    policy = MemoryPolicy(retrieval="lexical")
    with TemporaryDirectory(prefix="noverin-recall-") as workspace:
        db = Database(Path(workspace) / "recall.db")
        try:
            await db.initialize()
            # Seed the fixture directly, without bootstrapping the Host or model clients.
            scope = "memory-recall"
            stamp = "2000-01-01T00:00:00Z"
            repository = db.knowledge_repository("memory", scope)
            async with db.write_session() as session:
                session.add(ProjectModel(id=scope, name=scope, workspace=workspace, created_at=stamp, updated_at=stamp))
                await session.flush()
                for record in suite["records"]:
                    # Stable IDs and timestamps make tied rankings reproducible.
                    await repository.create({
                        **record, "status": "active", "updated_at": stamp,
                    }, session)
            retriever = KnowledgeRetriever(db)
            for case in suite["cases"]:
                hits, mode = await retriever.search(
                    repository, case["query"], scope=scope, policy=policy, limit=max(CUTOFFS),
                )
                if mode != policy.retrieval:
                    raise RuntimeError(f"Unexpected retrieval mode: {mode}")
                results.append(score_case(case, [hit["id"] for hit in hits]))
        finally:
            await db.engine.dispose()
    return {
        "suite": suite["suite"], "retrieval": policy.retrieval,
        "records": len(suite["records"]), "queries": len(results),
        "macro": {f"recall@{k}": mean(row[f"recall@{k}"] for row in results) for k in CUTOFFS},
        "incomplete_at_5": [row["id"] for row in results if row["missing"]],
        "cases": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--output", type=Path, help="Optionally save the JSON report to a local file")
    args = parser.parse_args()
    report = json.dumps(asyncio.run(evaluate(args.suite)), ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report + "\n", encoding="utf-8")
    else:
        print(report)


if __name__ == "__main__":
    main()
