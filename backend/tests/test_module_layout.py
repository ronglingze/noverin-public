"""Guard package resources, documentation links and dependency boundaries."""
from importlib import resources
from pathlib import Path

def test_context_vocabulary_and_alembic_templates_are_packaged():
    assert resources.files("noverin.harness.context").joinpath(
        "token_data", "o200k_base.tiktoken.gz"
    ).is_file()
    assert resources.files("noverin.database.migrations").joinpath("script.py.mako").is_file()


def test_documentation_links_resolve_after_package_relocation():
    """Guard documentation paths when files move between responsibility packages."""
    import re
    from urllib.parse import unquote

    root = Path(__file__).resolve().parents[2]
    documents = [
        root / "README.md",
        *sorted((root / "docs").rglob("*.md")),
    ]
    for document in documents:
        targets = re.findall(r"\[[^\]]+\]\(([^)]+)\)", document.read_text(encoding="utf-8"))
        for target in targets:
            local_path = target.split("#", 1)[0]
            if not local_path or local_path.startswith(("https://", "http://", "mailto:")):
                continue
            assert (document.parent / unquote(local_path)).exists(), (
                f"{document.relative_to(root)} contains a broken link: {target}"
            )


def test_dependencies_follow_module_boundaries():
    import ast
    from importlib.util import resolve_name

    root = Path(__file__).resolve().parents[1] / "src" / "noverin"
    forbidden = {
        "llm": {"harness", "application", "database", "api", "evals"},
        "harness": {"application", "database", "api", "evals"},
        "database": {"harness", "application", "llm", "api", "evals"},
        "api": {"application", "database", "harness", "llm", "evals"},
        "application": {"evals"},
    }
    violations = []
    for layer, targets in forbidden.items():
        blocked = {f"noverin.{target}" for target in targets}
        for path in (root / layer).rglob("*.py"):
            package = ".".join(("noverin", *path.relative_to(root).parent.parts))
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    imports = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    module = resolve_name("." * node.level + (node.module or ""), package)
                    imports = [module, *(f"{module}.{alias.name}" for alias in node.names)]
                else:
                    continue
                for name in imports:
                    if any(name == prefix or name.startswith(prefix + ".") for prefix in blocked):
                        violations.append(f"{path.relative_to(root)}:{node.lineno} imports {name}")
    assert not violations, "\n".join(violations)
