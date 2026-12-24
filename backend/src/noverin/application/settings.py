from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from ..api.protocol import RpcFault, required
from ..api.settings import ExecutionSettings, ExecutionSettingsResult
from ..config import Settings, ablation_overrides
from ..database.repositories.settings import SettingsRepository
from ..database.session import Database
from ..harness.policy import active_guidance
from ..llm.client import ModelClient
from .secrets import SecretStore
from .extensions.mcp_settings import McpSettings
from .workspace import WorkspaceService


class SettingsService:
    def __init__(self, database: Database, defaults: Settings):
        self.database = database
        self.defaults = defaults

    async def get(self, project_id: str | None = None, conversation_id: str | None = None) -> dict:
        async with self.database.sessions() as session:
            return await SettingsRepository(session).get(project_id, conversation_id)

    async def update(
        self, values: ExecutionSettings, project_id: str | None = None, conversation_id: str | None = None,
    ) -> dict:
        async with self.database.write_session() as session:
            return await SettingsRepository(session).replace(
                project_id, conversation_id, values.model_dump_json(exclude_none=True),
            )

    async def resolve(
        self, project_id: str, conversation_id: str | None, transaction: AsyncConnection | None = None,
    ) -> dict:
        if transaction is None:
            async with self.database.engine.connect() as active:
                await active.exec_driver_sql("BEGIN")
                return await self.resolve(project_id, conversation_id, active)
        saved = await SettingsRepository.model_preferences(transaction)
        providers = {
            item["provider"]: {key: item[key] for key in ("model", "base_url", "api_style", "context_window") if item.get(key)}
            for item in saved.get("providers", [])
        }
        default_provider = self.defaults.provider
        providers[default_provider] = {
            "model": self.defaults.model, "base_url": self.defaults.base_url, **providers.get(default_provider, {}),
        }
        provider = saved.get("default_provider", default_provider)
        config = {
            "provider": provider, **providers.get(provider, {}),
            "max_steps": self.defaults.max_steps, "timeout_seconds": 1800,
        }
        versions = {}
        scopes = [("application", None, None), ("project", project_id, None)]
        if conversation_id is not None:
            scopes.append(("conversation", None, conversation_id))
        for name, pid, cid in scopes:
            row = await SettingsRepository.overrides(transaction, pid, cid)
            values = row["values"]
            if values.get("provider") and values["provider"] != config["provider"]:
                for field in ("model", "base_url", "api_style", "context_window"):
                    config.pop(field, None)
                config.update(providers.get(values["provider"], {}))
            if values.get("model") and values["model"] != config.get("model"):
                config.pop("context_window", None)
            config.update(values)
            versions[name] = row["version"]
        if not config.get("model") or not config.get("base_url"):
            raise ValueError("Configure the selected provider model and base URL")
        config["credential_base_url"] = providers.get(config["provider"], {}).get("base_url")
        roles = {}
        for role in ("reflection", "maintenance", "summary", "skill_learning"):
            preference = saved.get(role, {})
            if preference.get("enabled") is False:
                roles[role] = None
            elif preference.get("inherit_main", True):
                roles[role] = {key: config[key] for key in ("provider", "model", "base_url", "api_style", "credential_base_url") if key in config}
            elif selected := preference.get("provider"):
                role_config = {"provider": selected, **providers.get(selected, {})}
                if preference.get("model"):
                    role_config["model"] = preference["model"]
                roles[role] = role_config if role_config.get("model") and role_config.get("base_url") else None
            else:
                roles[role] = None
        config.update({key: getattr(self.defaults, key) for key in (
            "run_warning_tokens", "run_finalization_tokens", "run_hard_tokens",
            "run_warning_model_calls", "run_finalization_model_calls", "run_hard_model_calls",
            "context_strategy", "context_asynchronous", "context_background_percent", "context_compact_percent",
            "context_recent_tokens", "context_summary_tokens", "context_summary_output_tokens",
            "memory_enabled", "memory_retrieval", "memory_extraction", "memory_review_mode", "memory_consolidation", "memory_top_k", "memory_tokens", "memory_trace_chars", "memory_vector_candidates", "memory_min_similarity", "memory_skill_learning",
        )})
        config.update(ablation_overrides(self.defaults.ablation))
        if config["provider"] == "deepseek" and config.get("api_style", "chat_completions") == "chat_completions":
            config["recovery_prompt_rules"] = active_guidance(self.defaults.data_dir, config["model"], config["base_url"])
        return {**config, "ablation": self.defaults.ablation, "versions": versions, "roles": roles}


class ModelSettingsService:
    """Provider preferences, connectivity checks, and scoped overrides."""

    def __init__(
        self, db: Database, settings: Settings, secrets: SecretStore,
        workspace: WorkspaceService, overrides: SettingsService,
        mcp: McpSettings, running: dict[str, asyncio.Task],
    ):
        self.db, self.settings, self.secrets = db, settings, secrets
        self.workspace, self.overrides, self.mcp, self.running = workspace, overrides, mcp, running

    async def _model_view(self) -> dict[str, Any]:
        saved = await self.db.get_json("model_settings", {})
        default_provider = saved.get("default_provider", self.settings.provider)
        known = {item.get("provider"): item for item in saved.get("providers", [])}
        providers = []
        labels = {
            "openai": "OpenAI",
            "qwen": "Qwen",
            "deepseek": "DeepSeek",
            "anthropic": "Anthropic",
        }
        for name in labels:
            item = known.get(name, {})
            configured = bool(self.secrets.get(name) or (name == self.settings.provider and self.settings.api_key))
            providers.append(
                {
                    "provider": name,
                    "label": labels[name],
                    "model": item.get("model") or (self.settings.model if name == self.settings.provider else ""),
                    "base_url": item.get("base_url") or (self.settings.base_url if name == self.settings.provider else None),
                    "api_style": item.get(
                        "api_style",
                        "anthropic_messages" if name == "anthropic" else "chat_completions",
                    ),
                    "configured": configured,
                    "context_window": item.get("context_window"),
                    "key_source": self.secrets.source(name) if self.secrets.get(name) else ("environment" if configured else "none"),
                }
            )
        role_default = {"enabled": True, "inherit_main": True, "provider": None, "model": None}
        roles = {key: saved.get(key, role_default) for key in ("reflection", "maintenance", "summary", "skill_learning")}
        return {
            "default_provider": default_provider,
            "providers": providers,
            **roles,
            "active_provider": default_provider,
            "active_model": next((p["model"] for p in providers if p["provider"] == default_provider), ""),
            "active_roles": {
                "main": {
                    "enabled": True,
                    "provider": default_provider,
                    "model": next((p["model"] for p in providers if p["provider"] == default_provider), ""),
                },
                **{
                    k: {
                        "enabled": v["enabled"],
                        "provider": default_provider if v.get("inherit_main", True) else v.get("provider"),
                        "model": (
                            next((p["model"] for p in providers if p["provider"] == default_provider), "")
                            if v.get("inherit_main", True)
                            else v.get("model")
                        ),
                    }
                    for k, v in roles.items()
                },
            },
            "restart_required": await self.mcp.mcp_restart_required(),
            "restart_supported": True,
            "restart_blocked_by_run_ids": [rid for rid, task in self.running.items() if not task.done()],
            "can_restart": not any(not task.done() for task in self.running.values()),
        }

    @staticmethod
    def _validate_provider_url(value: str) -> None:
        parts = urlsplit(value)
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise RpcFault(-32602, "Provider base URL must be HTTP(S), with no embedded credentials, query, or fragment")

    async def model_settings_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._model_view()

    async def model_settings_update(self, params: dict[str, Any]) -> dict[str, Any]:
        allowed = {"openai", "qwen", "deepseek", "anthropic"}
        provider = required(params, "default_provider")
        if provider not in allowed or not isinstance(params.get("providers"), list):
            raise RpcFault(-32602, "Invalid model settings")
        clean = []
        for item in params["providers"]:
            if not isinstance(item, dict) or item.get("provider") not in allowed:
                raise RpcFault(-32602, "Unsupported provider")
            row = {key: item.get(key) for key in ("provider", "model", "base_url", "api_style", "context_window") if item.get(key)}
            if row.get("base_url"):
                self._validate_provider_url(row["base_url"])
            secret = item.get("api_key")
            if secret:
                self.secrets.set(row["provider"], str(secret))
            clean.append(row)
        saved = {"default_provider": provider, "providers": clean}
        for key in ("reflection", "maintenance", "summary", "skill_learning"):
            role = params.get(key) or {}
            if not isinstance(role, dict) or role.get("provider") not in allowed | {None}:
                raise RpcFault(-32602, f"Invalid {key} settings")
            saved[key] = {
                "enabled": bool(role.get("enabled", True)), "inherit_main": bool(role.get("inherit_main", True)),
                "provider": role.get("provider"), "model": str(role["model"]) if role.get("model") else None,
            }
        await self.db.set_json("model_settings", saved)
        return await self._model_view()

    async def model_settings_test(self, params: dict[str, Any]) -> dict[str, Any]:
        started = asyncio.get_running_loop().time()
        config = dict(params)
        provider = str(config.get("provider") or self.settings.provider)
        saved = await self.db.get_json("model_settings", {})
        provider_config = next((p for p in saved.get("providers", []) if p.get("provider") == provider), {})
        base_url = str(config.get("base_url") or provider_config.get("base_url") or self.settings.base_url)
        official_hosts = {
            "openai": {"api.openai.com"},
            "qwen": {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope-us.aliyuncs.com"},
            "deepseek": {"api.deepseek.com"},
            "anthropic": {"api.anthropic.com"},
        }
        endpoint = urlsplit(base_url)
        official = (
            endpoint.scheme == "https"
            and endpoint.hostname in official_hosts.get(provider, set())
            and endpoint.username is None and endpoint.password is None
            and endpoint.port in {None, 443}
        )
        if not config.get("api_key"):
            if not official:
                return {
                    "success": False, "provider": provider,
                    "model": config.get("model", self.settings.model), "duration_ms": 0,
                    "error": "已保存的 API Key 仅能发送到提供商官方 HTTPS 端点；自定义地址测试请单独输入 Key。",
                }
            config["api_key"] = self.secrets.get(provider) or (self.settings.api_key if provider == self.settings.provider else "")
        config["base_url"] = base_url
        client = ModelClient(self.settings, config)
        try:
            await client.complete([{"role": "user", "content": "Reply with OK."}])
            success = True
        except (httpx.HTTPError, KeyError, RuntimeError, ValueError):
            success = False
        return {
            "success": success,
            "provider": config.get("provider", self.settings.provider),
            "model": config.get("model", self.settings.model),
            "duration_ms": round((asyncio.get_running_loop().time() - started) * 1000),
        }

    """Application, project, and conversation execution settings."""

    async def _settings_scope(self, params: dict) -> tuple[str | None, str | None]:
        scope = params.get("scope", "application")
        if scope == "application":
            return None, None
        if scope == "project":
            project = await self.workspace.require_project({"project_id": required(params, "project_id")})
            return project["id"], None
        if scope == "conversation":
            conversation = await self.workspace.require_conversation(str(required(params, "conversation_id")))
            return None, conversation["id"]
        raise RpcFault(-32602, "Invalid settings scope")

    async def settings_get(self, params: dict) -> dict:
        result = await self.overrides.get(*await self._settings_scope(params))
        return ExecutionSettingsResult.model_validate(result).model_dump(mode="json", exclude_none=True)

    async def settings_update(self, params: dict) -> dict:
        try:
            values = ExecutionSettings.model_validate(params.get("values", {}))
        except ValidationError as exc:
            raise RpcFault(-32602, "Invalid execution settings", exc.errors(include_input=False, include_context=False)) from exc
        if values.base_url:
            self._validate_provider_url(str(values.base_url))
        result = await self.overrides.update(values, *await self._settings_scope(params))
        return ExecutionSettingsResult.model_validate(result).model_dump(mode="json", exclude_none=True)

    async def active_model_config(self) -> dict[str, Any]:
        saved = await self.db.get_json("model_settings", {})
        provider = saved.get("default_provider", self.settings.provider)
        item = next((p for p in saved.get("providers", []) if p.get("provider") == provider), {})
        return {"provider": provider, **item, "api_key": self.secrets.get(provider)}
