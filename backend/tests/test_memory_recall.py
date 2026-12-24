import json
from statistics import mean

import pytest

from noverin.evals.memory_recall import CUTOFFS, DEFAULT_SUITE, evaluate, load_suite, score_case


def test_recall_counts_distinct_positive_records_at_each_cutoff():
    case = {"id": "multi", "relevant": ["a", "b", "c"]}
    row = score_case(case, ["other", "a", "a", "b", "other", "c"])
    assert row["recall@1"] == 0
    assert row["recall@3"] == 1 / 3
    assert row["recall@5"] == 2 / 3
    assert row["missing"] == ["c"]
    assert score_case(case, [])["missing"] == ["a", "b", "c"]


@pytest.mark.parametrize("labels", [[], ["unknown"], ["docker", "docker"]])
def test_invalid_labels_are_rejected(tmp_path, labels):
    suite = load_suite()
    suite["cases"][0]["relevant"] = labels
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(suite), encoding="utf-8")
    with pytest.raises(ValueError, match="relevant IDs"):
        load_suite(path)


async def test_sqlite_recall_report_matches_labels():
    suite = load_suite()
    root = DEFAULT_SUITE.parents[3]
    assert all((root / record["source"]).is_file() for record in suite["records"])
    report = await evaluate()
    assert report["retrieval"] == "lexical"
    assert report["records"] == len(suite["records"]) > max(CUTOFFS)
    assert report["queries"] == len(suite["cases"]) >= 12
    rows = report["cases"]
    for case, row in zip(suite["cases"], rows, strict=True):
        assert row["id"] == case["id"]
        assert len(row["ranked"]) <= max(CUTOFFS)
        assert set(row["missing"]) == set(case["relevant"]) - set(row["ranked"])
    assert report["incomplete_at_5"] == [row["id"] for row in rows if row["missing"]]
    assert any(len(row["relevant"]) > 1 for row in rows)
    for k in CUTOFFS:
        recalls = [
            sum(key in row["ranked"][:k] for key in row["relevant"]) / len(row["relevant"])
            for row in rows
        ]
        assert report["macro"][f"recall@{k}"] == mean(recalls) > 0
