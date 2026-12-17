from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from ..tools.names import LEGACY_PERMISSION_NAMES
from ...util import now, uid

PermissionDecision = Literal["allow", "ask", "deny"]
ApprovalDecision = bool | Literal["run_app"]
WORKSPACE_WRITE_RULE = "workspace.write"
WORKSPACE_WRITE_TOOLS = frozenset({"write", "edit"})


class PermissionRuleRepositoryPort(Protocol):
    async def list_for_tools(self, names: tuple[str, ...]) -> list[dict]: ...

    async def add(self, rule: dict, session: Any) -> None: ...

    async def list_rules(self, limit: int, offset: int) -> list[dict]: ...

    async def revoke(self, rule_id: str, session: Any = None) -> bool: ...


@dataclass(frozen=True)
class PermissionVerdict:
    effect: str
    rule_id: str | None = None

    @property
    def decided(self) -> bool:
        return self.effect in {"allow", "deny"}


class PermissionRuleStore:
    """按精确参数或受约束能力匹配当前作用域的授权规则。"""

    MATCHER_VERSION = 3
    SIGNED_FIELDS = ("id", "tool_name", "effect", "scope", "scope_id", "description", "created_at")

    def __init__(self, repository: PermissionRuleRepositoryPort, *, signing_key: bytes | None = None) -> None:
        self.repository = repository
        self.signing_key = signing_key

    def set_signing_key(self, signing_key: bytes) -> None:
        if len(signing_key) < 32:
            raise ValueError("permission signing key must be at least 32 bytes")
        self.signing_key = signing_key

    def _digest(self, payload: dict[str, Any]) -> str:
        if self.signing_key is None:
            raise RuntimeError("persistent permission signing key is unavailable")
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return hmac.new(self.signing_key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()

    def matcher_for(self, rule: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
        payload = {"version": self.MATCHER_VERSION, **{field: rule[field] for field in self.SIGNED_FIELDS},
                   "arguments": arguments}
        return {"version": self.MATCHER_VERSION, "rule_hmac": self._digest(payload)}

    def _matches(self, rule: dict[str, Any], arguments: dict[str, Any]) -> bool:
        matcher = rule["matcher"]
        if not isinstance(matcher, dict) or matcher.get("version") != self.MATCHER_VERSION:
            return False
        signature = matcher.get("rule_hmac")
        if self.signing_key is None or not isinstance(signature, str) or not signature.isascii():
            return False
        return hmac.compare_digest(signature, self.matcher_for(rule, arguments)["rule_hmac"])

    def _legacy_match(self, matcher: Any, arguments: dict[str, Any]) -> bool:
        if self.signing_key is None or not isinstance(matcher, dict) or matcher.get("version") != 2:
            return False
        signature = matcher.get("arguments_hmac")
        return isinstance(signature, str) and signature.isascii() and hmac.compare_digest(signature, self._digest(arguments))

    async def evaluate(
        self,
        *,
        tool_name: str,
        conversation_id: str | None,
        run_id: str,
        arguments: dict[str, Any],
        project_id: str | None = None,
        default: PermissionDecision = "ask",
        desktop_app_granted: bool = False,
        desktop: bool = False,
        workspace_write: str | None = None,
        legacy_arguments: dict[str, Any] | None = None,
    ) -> PermissionVerdict:
        if default == "deny":
            return PermissionVerdict("deny")
        legacy_name = LEGACY_PERMISSION_NAMES.get(tool_name)
        names: tuple[str, ...] = (tool_name, legacy_name) if legacy_name else (tool_name,)
        if workspace_write and tool_name in WORKSPACE_WRITE_TOOLS and not desktop:
            names += (WORKSPACE_WRITE_RULE,)
        rows = await self.repository.list_for_tools(names)
        candidates: list[tuple[int, dict]] = []
        requires_review = False
        for row in rows:
            scope = str(row["scope"])
            scope_id = str(row["scope_id"])
            if scope == "global" and scope_id != (project_id or "*"):
                continue
            if scope == "run" and scope_id != run_id:
                continue
            if scope == "conversation" and scope_id != (conversation_id or ""):
                continue
            if scope not in {"global", "conversation", "run"}:
                continue
            match_arguments = arguments
            if row["tool_name"] == WORKSPACE_WRITE_RULE:
                if WORKSPACE_WRITE_RULE not in names or scope != "run" or row["effect"] != "allow":
                    continue
                match_arguments = {"run_id": run_id, "workspace": workspace_write}
            elif row["tool_name"] != tool_name and arguments.get("tool_name") == tool_name:
                match_arguments = {**arguments, "tool_name": row["tool_name"]}
            previous = legacy_arguments
            if previous is not None and row["tool_name"] != tool_name:
                previous = {**previous, "tool_name": row["tool_name"]}
            # Only arguments were covered by v2. A match can ask for approval,
            # but it cannot make the old effect or scope authoritative.
            if self._legacy_match(row["matcher"], match_arguments) or (
                previous is not None and self._legacy_match(row["matcher"], previous)
            ):
                requires_review = True
                continue
            # Exact arguments cannot bind a desktop operation to a live target.
            if desktop and row["effect"] == "allow":
                continue
            if not self._matches(row, match_arguments) and (
                row["effect"] != "deny" or previous is None or not self._matches(row, previous)
            ):
                continue
            priority = {"global": 1, "conversation": 2, "run": 3}[scope]
            candidates.append((priority, row))
        if not candidates:
            if requires_review:
                return PermissionVerdict("ask")
            return PermissionVerdict("allow" if desktop_app_granted else default)
        # A matching deny takes precedence. Within each effect, prefer the
        # narrowest scope and then the newest matching rule.
        _, selected = max(candidates, key=lambda pair: (pair[1]["effect"] == "deny", pair[0], pair[1]["created_at"]))
        return PermissionVerdict(str(selected["effect"]), str(selected["id"]))

    async def add(
        self,
        *,
        tool_name: str,
        effect: str,
        scope: str,
        scope_id: str,
        arguments: dict[str, Any],
        description: str,
        session: Any,
    ) -> dict[str, Any]:
        if effect not in {"allow", "deny"}:
            raise ValueError("permission effect must be allow or deny")
        if scope not in {"run", "conversation", "global"}:
            raise ValueError("permission scope must be run, conversation, or global")
        rule: dict[str, Any] = {
            "id": uid(),
            "tool_name": tool_name,
            "effect": effect,
            "scope": scope,
            "scope_id": scope_id if scope != "global" or scope_id != "" else "*",
            "description": description,
            "created_at": now(),
        }
        rule["matcher"] = self.matcher_for(rule, arguments)
        await self.repository.add(rule, session)
        return rule
