from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


Provider = Literal["openai", "qwen", "deepseek", "anthropic"]
ApiStyle = Literal["chat_completions", "responses", "anthropic_messages"]


class ExecutionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    provider: Provider | None = None
    model: str | None = Field(default=None, min_length=1, max_length=150)
    base_url: HttpUrl | None = None
    api_style: ApiStyle | None = None
    context_window: int | None = Field(default=None, ge=2, strict=True)
    max_steps: int | None = Field(default=None, ge=1, le=1000)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)


class ExecutionSettingsResult(BaseModel):
    values: ExecutionSettings
    version: int = Field(ge=0)


class SettingsScopeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: Literal["application", "project", "conversation"] = "application"
    project_id: str | None = None
    conversation_id: str | None = None


class SettingsUpdateParams(SettingsScopeParams):
    values: ExecutionSettings = Field(default_factory=ExecutionSettings)
