"""Exercise the real upstream rg executable, not a mocked search engine."""
import json
import shutil

import pytest

from noverin.harness.tools.ripgrep import search


@pytest.fixture
def rg():
    executable = shutil.which("rg")
    assert executable, "Install the required ripgrep dependency before running tests"
    return (executable,)


def test_ripgrep_respects_ignore_rules_and_path_scope(tmp_path, rg):
    (tmp_path / "docs").mkdir()
    (tmp_path / "ignored").mkdir()
    (tmp_path / ".gitignore").write_text("ignored/\n*.log\n!keep.log\n")
    (tmp_path / "docs" / ".ignore").write_text("private.txt\n")
    (tmp_path / "docs" / "visible.txt").write_text("first\nNeedle content\nthird")
    (tmp_path / "docs" / "private.txt").write_text("needle")
    (tmp_path / "docs" / "binary.txt").write_bytes(b"needle\x00")
    (tmp_path / "ignored" / "no.txt").write_text("needle")
    (tmp_path / "ignore.log").write_text("needle")
    (tmp_path / "keep.log").write_text("needle")
    result = json.loads(search(tmp_path, ".", "**/*.txt", contents=False, command=rg))
    assert set(result["matches"]) == {"docs/visible.txt", "docs/binary.txt"}
    result = json.loads(search(tmp_path, ".", "needle", contents=True, glob="*.txt",
                               case_sensitive=False, command=rg))
    assert result == {"matches": [{"path": "docs/visible.txt", "line": 2,
                                  "text": "Needle content", "line_truncated": False}],
                      "truncated": False}
    result = json.loads(search(tmp_path, "ignored", "needle", contents=True, command=rg))
    assert result["matches"] == []
    result = json.loads(search(tmp_path, "docs", "needle", contents=True,
                               case_sensitive=False, command=rg))
    assert {row["path"] for row in result["matches"]} == {"docs/visible.txt"}
    result = json.loads(search(tmp_path, ".", "needle", contents=True,
                               case_sensitive=False, limit=1, command=rg))
    assert len(result["matches"]) == 1 and result["truncated"]


def test_ripgrep_literal_matching_and_bounded_preview(tmp_path, rg):
    (tmp_path / "code.py").write_text("x" * 1000 + "a.b" + "z" * 1000)
    (tmp_path / "other.py").write_text("axb")
    result = json.loads(search(tmp_path, ".", "a.b", contents=True, command=rg))
    assert len(result["matches"]) == 1
    match = result["matches"][0]
    assert match["path"] == "code.py"
    assert "a.b" in match["text"] and len(match["text"]) <= 500
    assert match["line_truncated"]


def test_ripgrep_does_not_follow_external_symlinks(tmp_path, rg):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("private-marker")
    try:
        (workspace / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert json.loads(search(workspace, ".", "private-marker", contents=True,
                             command=rg))["matches"] == []
    with pytest.raises(ValueError, match="escapes"):
        search(workspace, "link", "*", contents=False, command=rg)


def test_missing_ripgrep_fails_without_fallback(tmp_path, monkeypatch):
    from noverin.harness.security.sandbox import SandboxSupervisor
    from noverin.harness.tools import file_search

    monkeypatch.setattr(file_search.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="ripgrep is required"):
        file_search.search_files(
            SandboxSupervisor(tmp_path), "needle", directory=".", limit=10, contents=True,
        )
