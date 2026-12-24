"""Project a bounded visual history into requests without persisting image bytes."""

import base64
import json
import re
import struct
from math import ceil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .manager import ContextLimitError, TokenEstimator

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_SCREENSHOT_BYTES = 10_000_000
MAX_VISUAL_HISTORY = 8
VISUAL_PRUNE_BATCH = 4
MAX_VISUAL_BYTES = 16_000_000


def attach_desktop_screenshot(
    messages: list[dict[str, Any]], available_tokens: int, *, data_dir: Path,
    provider: str, api_style: str | None, estimator: TokenEstimator,
    allow_deepseek: bool = False,
    screenshot_tool_name: str | tuple[str, ...] = "mcp__agent_desktop__desktop_screenshot",
    strict_budget: bool = False,
    diagnostics: Callable[[dict[str, Any]], None] | None = None,
    caption: str = "Use the attached screenshot as visual context. Verify actions with a fresh Accessibility snapshot.",
) -> tuple[dict[str, Any] | None, int]:
    """Attach recent explicitly requested observations, oldest to newest.

    Rebuild the bounded image window from retained tool results in the current
    user turn. Drop four old references whenever eight accumulate; deduplicate
    repeated observations. Compaction may remove more history. Checkpoints and
    traces retain references, not Base64. Old screenshots are optional when
    the current request budget is tight; a fresh strict observation is not.
    """
    selected: list[dict[str, Any]] = []
    excluded: dict[str, str] = {}

    def report(reason: str | None = None) -> None:
        if diagnostics is not None:
            diagnostics({"images": list(reversed(selected)), "excluded": dict(excluded),
                         "available_tokens": available_tokens, "reason": reason})

    supported = provider in {"openai", "anthropic"} or (allow_deepseek and provider == "deepseek")
    if not supported or (available_tokens <= 0 and not strict_budget):
        report("unsupported_provider" if not supported else "token_budget")
        return None, 0
    names = (screenshot_tool_name,) if isinstance(screenshot_tool_name, str) else screenshot_tool_name
    start = max((i for i, item in enumerate(messages) if item.get("role") == "user"), default=-1)
    last_assistant = max((i for i, item in enumerate(messages) if item.get("role") == "assistant"), default=-1)
    observations: dict[str, tuple[dict[str, Any], bool]] = {}
    for index, item in enumerate(messages[start + 1:], start + 1):
        if item.get("role") != "tool" or item.get("name") not in names:
            continue
        try:
            payload = json.loads(item.get("content") or "")
        except (ValueError, TypeError):
            continue
        ref = payload.get("screenshot_ref") if isinstance(payload, dict) else None
        if not isinstance(ref, str) or re.fullmatch(r"[0-9a-f]{32}", ref) is None:
            continue
        if payload.get("isError"):
            continue
        # A new observation of the same image refreshes its position, without
        # accumulating duplicate pixels.
        observations.pop(ref, None)
        excluded.pop(ref, None)
        observations[ref] = (payload, index > last_assistant)
        if len(observations) >= MAX_VISUAL_HISTORY:
            for old_ref in list(observations)[:VISUAL_PRUNE_BATCH]:
                del observations[old_ref]
                excluded[old_ref] = "history_prune"

    attached: list[list[dict[str, Any]]] = []
    total_cost = total_bytes = 0
    def exclude_remaining(ref: str, reason: str) -> None:
        refs = list(observations)
        for old_ref in refs[:refs.index(ref) + 1]:
            excluded[old_ref] = reason

    for ref, (payload, fresh) in reversed(list(observations.items())):
        try:
            image_path = data_dir / "screenshots" / f"{ref}.png"
            if not image_path.is_file():
                excluded[ref] = "file_missing"
                continue
            size = image_path.stat().st_size
            if size > MAX_SCREENSHOT_BYTES:
                excluded[ref] = "image_size_limit"
                continue
            if total_bytes + size > MAX_VISUAL_BYTES:
                exclude_remaining(ref, "total_bytes_budget")
                break
            with image_path.open("rb") as file:
                header = file.read(24)
                if len(header) != 24 or header[:16] != PNG_SIGNATURE + b"\x00\x00\x00\x0dIHDR":
                    excluded[ref] = "invalid_png"
                    continue
                width, height = struct.unpack(">II", header[16:24])
                if not width or not height:
                    excluded[ref] = "invalid_dimensions"
                    continue
                if provider == "deepseek":
                    image_tokens = 1_024
                elif provider == "anthropic":
                    # Estimate on the original size, before any provider downscaling.
                    image_tokens = ceil(width / 28) * ceil(height / 28)
                else:
                    # Cover high-base low-detail models and use a conservative patch multiplier.
                    image_tokens = max(2_833, 3 * ceil(width / 32) * ceil(height / 32))
                image_caption = (
                    f"Desktop observation {ref} ({width}x{height}). "
                    "Observations are ordered oldest to newest and may be stale after actions. "
                    + caption
                )
                origin = payload.get("origin")
                if (isinstance(origin, list) and len(origin) == 2
                        and all(type(coordinate) is int and coordinate >= 0 for coordinate in origin)):
                    image_caption += f" Crop origin: ({origin[0]}, {origin[1]}). Add this offset to crop coordinates."
                cost = image_tokens + estimator.count_message({"role": "user", "content": image_caption})
                if total_cost + cost > available_tokens:
                    exclude_remaining(ref, "token_budget")
                    if strict_budget and fresh and not attached:
                        report("strict_token_budget")
                        raise ContextLimitError("Requested desktop screenshot exceeds the remaining input budget")
                    break
                image = file.read(min(MAX_SCREENSHOT_BYTES, MAX_VISUAL_BYTES - total_bytes) - len(header) + 1)
                actual_size = len(header) + len(image)
                if actual_size > MAX_SCREENSHOT_BYTES or total_bytes + actual_size > MAX_VISUAL_BYTES:
                    exclude_remaining(ref, "bytes_budget")
                    break
            encoded = base64.b64encode(header + image).decode("ascii")
        except ContextLimitError:
            raise  # ContextLimitError is a ValueError; preserve the hard budget failure.
        except (OSError, ValueError, TypeError):
            excluded[ref] = "image_read_error"
            continue
        detail = "original" if provider == "deepseek" else "low"
        blocks: list[dict[str, Any]]
        if provider == "anthropic":
            blocks = [
                {"type": "text", "text": image_caption},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": encoded}},
            ]
        elif api_style == "responses":
            blocks = [
                {"type": "input_text", "text": image_caption},
                {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}", "detail": detail},
            ]
        else:
            blocks = [
                {"type": "text", "text": image_caption},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/png;base64,{encoded}", "detail": detail,
                }},
            ]
        attached.append(blocks)
        selected.append({"ref": ref, "width": width, "height": height, "bytes": actual_size,
                         "image_tokens_est": image_tokens, "detail": detail,
                         "origin": origin if isinstance(origin, list) and len(origin) == 2
                         and all(type(c) is int and c >= 0 for c in origin) else None})
        total_cost += cost
        total_bytes += actual_size
    report()
    if not attached:
        return None, 0
    return {"role": "user", "content": [block for pair in reversed(attached) for block in pair]}, total_cost
