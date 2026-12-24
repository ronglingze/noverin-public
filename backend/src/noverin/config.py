from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

SOURCE = Path(__file__).resolve().parents[2]
ROOT = SOURCE if (SOURCE / "pyproject.toml").exists() else Path.home() / ".noverin"
load_dotenv(ROOT / ".env")
load_dotenv(ROOT.parent / ".env")
_RUN_HARD_TOKENS = int(os.getenv("NOVERIN_RUN_HARD_TOKENS", "0"))
CONTEXT_ABLATIONS = ("full", "no-context", "rolling-summary", "progressive-compression", "hybrid-sync")
MEMORY_ABLATIONS = ("full", "no-memory", "bm25-only", "embedding-only")
TOOLS_ABLATIONS = ("full", "no-tools", "no-code-mode", "no-lazy-mcp", "no-parallel-tools")
ABLATIONS = tuple(dict.fromkeys((*CONTEXT_ABLATIONS, *MEMORY_ABLATIONS, *TOOLS_ABLATIONS)))


def ablation_overrides(mode: str) -> dict:
    """Single experiment selector; only alter the targeted module."""
    if mode not in ABLATIONS:
        raise ValueError(f"Invalid ablation: {mode}; choose from {ABLATIONS}")
    return {
        "full": {},
        "no-context": {"context_strategy": "none", "context_asynchronous": False},
        "no-memory": {"memory_enabled": False},
        "rolling-summary": {"context_strategy": "rolling", "context_asynchronous": False},
        "progressive-compression": {"context_strategy": "progressive", "context_asynchronous": False},
        "hybrid-sync": {"context_strategy": "hybrid", "context_asynchronous": False},
        "bm25-only": {"memory_retrieval": "lexical"},
        "embedding-only": {"memory_retrieval": "semantic"},
    }.get(mode, {})



def _path(name: str, default: Path) -> Path:
    raw = os.getenv(name, "").strip()
    return Path(raw).expanduser().resolve() if raw else default.resolve()


@dataclass(frozen=True)
class Settings:
    """集中读取环境配置；数据目录与工作目录可分别覆盖。"""

    provider: str = field(default_factory=lambda: os.getenv("NOVERIN_PROVIDER", "openai"))
    model: str = field(default_factory=lambda: os.getenv("NOVERIN_MODEL", "gpt-4.1-mini"))
    api_key: str = field(default_factory=lambda: os.getenv("NOVERIN_API_KEY", ""), repr=False)
    base_url: str = field(default_factory=lambda: os.getenv("NOVERIN_BASE_URL", "https://api.openai.com/v1"))
    search_provider: str = os.getenv("NOVERIN_SEARCH_PROVIDER", "auto")
    tavily_api_key: str = os.getenv("NOVERIN_TAVILY_API_KEY", "")
    http_allow_private_network: bool = os.getenv("NOVERIN_HTTP_ALLOW_PRIVATE_NETWORK", "false").lower() == "true"
    host: str = os.getenv("NOVERIN_HOST", "127.0.0.1")
    host_token: str = os.getenv("NOVERIN_HOST_TOKEN", "")
    port: int = int(os.getenv("NOVERIN_PORT", "8765"))
    data_dir: Path = _path("NOVERIN_DATA_DIR", (ROOT / ".noverin" if ROOT == SOURCE else ROOT))
    user_skills_dir: Path = _path("NOVERIN_USER_SKILLS_DIR", Path.home() / ".noverin" / "skills")
    workspace_dir: Path = _path("NOVERIN_WORKSPACE_DIR", ROOT / "workspace")
    web_dir: Path | None = (
        _path("NOVERIN_WEB_DIR", ROOT / "web") if os.getenv("NOVERIN_WEB_DIR", "").strip() else None
    )
    allowed_origins: tuple[str, ...] = tuple(
        origin.strip()
        for origin in os.getenv(
            "NOVERIN_ALLOWED_ORIGINS",
            "http://localhost:8765,http://127.0.0.1:8765,http://[::1]:8765,http://127.0.0.1:5173",
        ).split(",")
        if origin.strip()
    )
    allowed_hosts: tuple[str, ...] = tuple(
        host.strip() for host in os.getenv("NOVERIN_ALLOWED_HOSTS", "localhost,127.0.0.1,::1").split(",") if host.strip()
    )
    computer_enabled: bool = os.getenv("NOVERIN_COMPUTER_ENABLED", "false").lower() == "true"
    # Only the one-task benchmark container may bypass the macOS Seatbelt requirement.
    benchmark_container: bool = (
        os.getenv("NOVERIN_BENCHMARK_CONTAINER", "false").lower() == "true"
        and Path(sys.argv[0]).name == "benchmark_worker.py"
    )
    max_steps: int = int(os.getenv("NOVERIN_MAX_STEPS", "20"))
    ablation: str = os.getenv("NOVERIN_ABLATION", "full")
    # Internal strategy fields remain for compatibility with snapshots and focused tests.
    context_strategy: str = "hybrid"
    context_asynchronous: bool = True
    context_background_percent: int = int(os.getenv("NOVERIN_CONTEXT_BACKGROUND_PERCENT", "75"))
    context_compact_percent: int = int(os.getenv("NOVERIN_CONTEXT_COMPACT_PERCENT", "90"))
    context_recent_tokens: int = int(os.getenv("NOVERIN_CONTEXT_RECENT_TOKENS", "20000"))
    context_summary_tokens: int = int(os.getenv("NOVERIN_CONTEXT_SUMMARY_TOKENS", "4096"))
    context_summary_output_tokens: int = int(os.getenv("NOVERIN_CONTEXT_SUMMARY_OUTPUT_TOKENS", "4096"))
    memory_enabled: bool = True
    memory_retrieval: str = "hybrid"
    memory_extraction: str = "trajectory"
    memory_review_mode: str = os.getenv("NOVERIN_MEMORY_REVIEW_MODE", "selective")
    memory_consolidation: bool = True
    memory_top_k: int = int(os.getenv("NOVERIN_MEMORY_TOP_K", "8"))
    memory_tokens: int = int(os.getenv("NOVERIN_MEMORY_TOKENS", "2048"))
    memory_trace_chars: int = int(os.getenv("NOVERIN_MEMORY_TRACE_CHARS", "24000"))
    memory_vector_candidates: int = int(os.getenv("NOVERIN_MEMORY_VECTOR_CANDIDATES", "256"))
    memory_min_similarity: float = float(os.getenv("NOVERIN_MEMORY_MIN_SIMILARITY", "0.25"))
    memory_skill_learning: bool = True
    memory_embedding_model: str = os.getenv("NOVERIN_MEMORY_EMBEDDING_MODEL", "")
    memory_embedding_base_url: str = os.getenv("NOVERIN_MEMORY_EMBEDDING_BASE_URL", "")
    memory_embedding_api_key: str = os.getenv("NOVERIN_MEMORY_EMBEDDING_API_KEY", "")
    run_warning_tokens: int = int(os.getenv("NOVERIN_RUN_WARNING_TOKENS", str(_RUN_HARD_TOKENS * 2 // 3)))
    run_finalization_tokens: int = int(os.getenv("NOVERIN_RUN_FINALIZATION_TOKENS", str(_RUN_HARD_TOKENS * 5 // 6)))
    run_hard_tokens: int = _RUN_HARD_TOKENS
    run_warning_model_calls: int = int(os.getenv("NOVERIN_RUN_WARNING_MODEL_CALLS", "16"))
    run_finalization_model_calls: int = int(os.getenv("NOVERIN_RUN_FINALIZATION_MODEL_CALLS", "20"))
    run_hard_model_calls: int = int(os.getenv("NOVERIN_RUN_HARD_MODEL_CALLS", "24"))

    def __post_init__(self) -> None:
        ablation_overrides(self.ablation)

    @property
    def database(self) -> Path:
        return self.data_dir / "noverin.db"

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.workspace_dir,
            self.data_dir / "artifacts",
            self.data_dir / "memory",
            self.data_dir / "skills",
            self.data_dir / "screenshots",
            self.data_dir / "settings",
        ):
            path.mkdir(parents=True, exist_ok=True)
