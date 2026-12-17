from typing import Any, Literal

from pydantic import BaseModel, Field

from .knowledge import KnowledgeScope, SkillCandidate
from .settings import ApiStyle, Provider
from .workbench import DeleteResult, EmptyParams, NonBlank, ProjectParams

McpPermission = Literal["human_approval", "allowed", "trusted", "forbidden"]


class ExecutionCapabilities(BaseModel):
    workspace_sandbox: str
    shell_workspace: bool
    mcp_workspace: bool
    host_process: bool


class SystemInfo(BaseModel):
    name: str
    protocol_version: int
    version: str
    provider: str
    model: str
    database: str
    workspace: str
    platform: str
    rpc_methods: list[str]
    execution_capabilities: ExecutionCapabilities


class AcceptedResult(BaseModel):
    accepted: bool


class ModelTestParams(EmptyParams):
    provider: Provider | None = None
    model: str | None = None
    base_url: str | None = None
    api_style: ApiStyle | None = None
    api_key: str | None = None


class ProviderInput(ModelTestParams):
    provider: Provider
    context_window: int | None = Field(default=None, ge=2, strict=True)


class ProviderPreferences(BaseModel):
    provider: Provider
    label: str
    model: str
    base_url: str | None
    api_style: ApiStyle
    configured: bool
    context_window: int | None = None
    key_source: str


class RoleSettings(EmptyParams):
    enabled: bool = True
    inherit_main: bool = True
    provider: Provider | None = None
    model: str | None = None


class ModelSettingsParams(EmptyParams):
    default_provider: Provider
    providers: list[ProviderInput]
    reflection: RoleSettings | None = None
    maintenance: RoleSettings | None = None
    summary: RoleSettings | None = None
    skill_learning: RoleSettings | None = None


class ActiveRole(BaseModel):
    enabled: bool
    provider: Provider | None
    model: str | None


class ModelSettingsResult(BaseModel):
    default_provider: Provider
    providers: list[ProviderPreferences]
    reflection: RoleSettings
    maintenance: RoleSettings
    summary: RoleSettings
    skill_learning: RoleSettings
    active_provider: Provider
    active_model: str
    active_roles: dict[str, ActiveRole]
    restart_required: bool
    restart_supported: bool
    restart_blocked_by_run_ids: list[str]
    can_restart: bool


class ModelTestResult(BaseModel):
    success: bool
    provider: str
    model: str | None
    duration_ms: int
    error: str | None = None


class SkillIdParams(ProjectParams):
    name: NonBlank
    scope: KnowledgeScope


class SkillInstallParams(SkillIdParams):
    scope: KnowledgeScope = "project"
    description: str = ""
    instructions: NonBlank
    candidate_id: NonBlank | None = None


class SkillRestoreParams(SkillIdParams):
    version: int = Field(ge=1)


class SkillToggleParams(SkillIdParams):
    enabled: bool


class SkillResource(BaseModel):
    path: str
    size_bytes: int


class Skill(BaseModel):
    name: str
    description: str
    scope: KnowledgeScope
    enabled: bool
    location: str
    resources: list[SkillResource] = Field(default_factory=list)
    project_id: str | None = None
    candidate_id: str | None = None
    discovered: bool = False
    version: int | None = None


class SkillVersion(BaseModel):
    name: str
    scope: KnowledgeScope
    version: int
    description: str
    instructions: str
    candidate_id: str | None = None
    created_at: str


class SkillVersionsResult(BaseModel):
    versions: list[SkillVersion]


class SkillResult(BaseModel):
    skill: Skill


class SkillDiagnostic(BaseModel):
    name: str
    scope: KnowledgeScope
    error: str


class McpSandbox(EmptyParams):
    filesystem: Literal["workspace", "readonly", "host"] = "workspace"
    network: Literal["allowed", "allowed_domains", "denied"] = "denied"
    readable_roots: list[str] = Field(default_factory=list)
    writable_roots: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)


class McpIdParams(EmptyParams):
    name: NonBlank


class McpToggleParams(McpIdParams):
    enabled: bool


class McpAddParams(McpToggleParams):
    enabled: bool = True
    command: NonBlank
    args: list[Any] = Field(default_factory=list)
    cwd: str | None = None
    permission: McpPermission = "human_approval"
    env: dict[str, str] = Field(default_factory=dict)
    startup_timeout_seconds: float = Field(default=20, gt=0)
    call_timeout_seconds: float = Field(default=60, gt=0)
    sandbox: McpSandbox = Field(default_factory=McpSandbox)


class McpServer(BaseModel):
    name: str
    command: str
    args: list[Any] = Field(default_factory=list)
    cwd: str | None = None
    permission: McpPermission = "human_approval"
    enabled: bool = True
    env_names: list[str]
    sandbox: McpSandbox | None = None
    startup_timeout_seconds: float | None = None
    call_timeout_seconds: float | None = None
    state: str
    tool_names: list[str]
    error: str | None
    started_at: str | None
    last_call_at: str | None
    restart_count: int
    sandboxed: bool
    sandbox_backend: str


class McpServerResult(BaseModel):
    server: McpServer
    restart_required: bool | None = None
    config_path: str | None = None


class McpDeleteResult(DeleteResult):
    restart_required: bool


class McpOverview(BaseModel):
    config_path: str
    error: str | None
    restart_required: bool
    servers: list[McpServer]


class ExtensionListResult(BaseModel):
    skills: list[Skill]
    skill_candidates: list[SkillCandidate]
    skill_diagnostics: list[SkillDiagnostic]
    mcp: McpOverview


class ExtensionPreviewParams(ProjectParams):
    input: NonBlank
    skill_scope: KnowledgeScope = "project"
    mcp_permission: McpPermission = "human_approval"


class ExtensionApplyParams(ExtensionPreviewParams):
    fingerprint: NonBlank
    confirmed: Literal[True]


class ImportItem(BaseModel):
    kind: Literal["skill", "mcp"]
    name: str
    source: str
    summary: str
    scope: KnowledgeScope | None = None


class ImportPlan(BaseModel):
    fingerprint: str
    items: list[ImportItem]
    actions: list[str]
    warnings: list[str]
    requires_download: bool
    requires_restart: bool
    source_path: str | None = None


class ExtensionPreviewResult(BaseModel):
    plan: ImportPlan


class ImportedSkill(BaseModel):
    name: str
    scope: KnowledgeScope
    source: str


class ExtensionApplyResult(BaseModel):
    skills: list[ImportedSkill]
    mcp_servers: list[McpServer]
    restart_required: bool


EXTENSION_METHODS = {
    "system.info": (ProjectParams, SystemInfo),
    "system.restart": (EmptyParams, AcceptedResult),
    "model_settings.get": (EmptyParams, ModelSettingsResult),
    "model_settings.update": (ModelSettingsParams, ModelSettingsResult),
    "model_settings.test": (ModelTestParams, ModelTestResult),
    "extension.list": (ProjectParams, ExtensionListResult),
    "extension.import.preview": (ExtensionPreviewParams, ExtensionPreviewResult),
    "extension.import.apply": (ExtensionApplyParams, ExtensionApplyResult),
    "skill.install": (SkillInstallParams, SkillResult),
    "skill.history": (SkillIdParams, SkillVersionsResult),
    "skill.restore": (SkillRestoreParams, SkillResult),
    "skill.set_enabled": (SkillToggleParams, SkillResult),
    "skill.delete": (SkillIdParams, DeleteResult),
    "mcp.add": (McpAddParams, McpServerResult),
    "mcp.set_enabled": (McpToggleParams, McpServerResult),
    "mcp.delete": (McpIdParams, McpDeleteResult),
}
