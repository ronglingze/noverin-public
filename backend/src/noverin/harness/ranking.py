"""Shared ranking primitives for memory and tool retrieval."""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable

Embed = Callable[[list[str]], Awaitable[list[list[float]]]]


def cosine(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    scale = math.hypot(*left) * math.hypot(*right)
    return sum(a * b for a, b in zip(left, right, strict=True)) / scale if scale else 0.0


def fuse(*rankings: list[str]) -> list[str]:
    """Reciprocal rank fusion, without mixing incomparable lexical and vector scores."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, key in enumerate(dict.fromkeys(ranking), 1):
            scores[key] = scores.get(key, 0.0) + 1 / (60 + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))
