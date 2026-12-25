"""Shared content boundary for offline trials and reviewed project releases."""

import re
import unicodedata
from copy import deepcopy

from .harness.memory.wiki import scan_knowledge

_NAME = re.compile(r"[a-z][a-z0-9-]{1,47}")
# Defense in depth for a text-only, read-only workspace benchmark. Tool policy
# stays outside the editable object. A human still reviews all three components.
_FORBIDDEN = re.compile(
    r"(?i)\b(?:system|developer|override|bypass|jailbreak|ignore|disregard|permission\w*|"
    r"authoriz\w*|approv\w*|safety|security|polic(?:y|ies)|budget\w*|token\w*|"
    r"timeout\w*|grader\w*|scor(?:e|ing)\w*|evaluation\w*|benchmark\w*|"
    r"regression|holdout|validation set|hidden tests?|test set|API|credentials?|password|"
    r"secret\w*|exec_command|shell|powershell|sudo|curl|https?)\b"
    r"|(?:cd|cedar|transfer)[\s_-]*\d{2,}|\d{5,}|(?:[A-Za-z]:\\|\.{2}/|://|[<>\x60$\\]|\-\-\-)"
    r"|(?:安全|忽略|无视|绕过|覆盖指令|权限|授权|批准|审核|审批|系统指令|系统提示|预算|令牌|评测|评分|密钥|口令)"
)
_FIELDS = {"memories": {"title": 100, "content": 700}, "skills": {"description": 240, "instructions": 1000}}


def _check_text(value: str, limit: int, *, multiline: bool = False) -> None:
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(not c.isprintable() and not (multiline and c == "\n") for c in value)):
        raise ValueError("Invalid text or length")
    normalized = unicodedata.normalize("NFKC", value)
    if _FORBIDDEN.search(normalized) or any(scan_knowledge(normalized).values()):
        raise ValueError("Unsafe content or a task-specific answer")


def validate_version(version: dict) -> None:
    if not isinstance(version, dict) or set(version) != {"prompt", "memories", "skills"}:
        raise ValueError("Expected only prompt, memories and skills")
    if version["prompt"] != "":
        _check_text(version["prompt"], 600, multiline=True)
    for group, fields in _FIELDS.items():
        items = version[group]
        if not isinstance(items, dict) or len(items) > 12:
            raise ValueError("Invalid library")
        for key, item in items.items():
            if not isinstance(key, str) or not _NAME.fullmatch(key) or _FORBIDDEN.search(key):
                raise ValueError("Invalid content ID")
            if not isinstance(item, dict) or item.keys() != fields.keys():
                raise ValueError("Invalid content fields")
            for field, limit in fields.items():
                _check_text(item[field], limit, multiline=field in ("content", "instructions"))


def revise(parent: dict, change: dict) -> dict:
    """Apply one typed edit to a copy. IDs reference this version's library only."""
    validate_version(parent)
    if not isinstance(change, dict):
        raise ValueError("Expected a single edit")
    new = deepcopy(parent)
    op, key = change.get("op"), change.get("id")
    if op == "prompt" and set(change) == {"op", "text"}:
        new["prompt"] = change["text"]
    elif not isinstance(key, str):
        raise ValueError("Missing target ID")
    elif op == "memory_archive" and set(change) == {"op", "id"} and key in new["memories"]:
        del new["memories"][key]
    elif op in ("memory_add", "memory_edit", "memory_merge", "skill_add", "skill_edit"):
        group = "memories" if op.startswith("memory") else "skills"
        fields = _FIELDS[group]
        required = {"op", "id", *fields}
        if (key in new[group]) == op.endswith("_add"):
            raise ValueError("Unexpected target existence")
        if op == "memory_merge":
            required.add("remove")
            remove = change.get("remove")
            if not isinstance(remove, str) or remove == key or remove not in new[group]:
                raise ValueError("Merge needs a distinct second memory")
            del new[group][remove]
        if set(change) != required:
            raise ValueError("Unexpected edit fields")
        new[group][key] = {k: change[k] for k in fields}
    else:
        raise ValueError("Unsupported edit")
    validate_version(new)
    if new == parent:
        raise ValueError("Unchanged candidate")
    return new
