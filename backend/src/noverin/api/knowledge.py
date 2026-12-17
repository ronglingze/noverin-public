from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .workbench import NonBlank, ProjectParams

KnowledgeScope = Literal["project", "user"]


class ReviewChecks(BaseModel):
    relevance: bool
    source: bool
    applicability: bool
    sensitive_information: bool
    prompt_injection: bool


class Review(BaseModel):
    reviewer: str
    checks: ReviewChecks
    reviewed_at: str


class MemoryScopeParams(ProjectParams):
    scope: KnowledgeScope = "project"


class MemoryIdParams(MemoryScopeParams):
    memory_id: NonBlank


class MemoryProposalParams(MemoryScopeParams):
    title: NonBlank
    summary: NonBlank
    content: NonBlank
    source_ref: NonBlank
    applicability: NonBlank


class MemoryReviseParams(MemoryProposalParams):
    memory_id: NonBlank
    applicability: str | None = None


class MemoryReviewParams(MemoryIdParams):
    checks: ReviewChecks


class MemoryQuarantineParams(MemoryIdParams):
    reason: NonBlank


class MemoryItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    title: str
    summary: str
    content: str
    status: str
    created_at: str
    updated_at: str
    access_count: int
    revision: int
    source_ref: str
    applicability: str
    risk_flags: dict[str, bool]
    review: Review | None = None


class CoreMemoryEntry(BaseModel):
    key: str
    value: str
    revision: int
    updated_at: str | None = None


class MemoryMaintenance(BaseModel):
    model_config = ConfigDict(extra="allow")

    last_run_at: str | None = None
    archived: int = 0


class MemoryListResult(BaseModel):
    core: str
    core_entries: list[CoreMemoryEntry]
    active: list[MemoryItem]
    archived: list[MemoryItem]
    candidates: list[MemoryItem]
    quarantined: list[MemoryItem]
    superseded: list[MemoryItem]
    active_count: int
    max_active: int
    maintenance: MemoryMaintenance


class MemoryResult(BaseModel):
    memory: MemoryItem


class MemoryHistoryResult(BaseModel):
    versions: list[MemoryItem]


class WikiListParams(ProjectParams):
    status: str | None = None


class WikiIdParams(ProjectParams):
    entry_id: NonBlank


class WikiProposeParams(ProjectParams):
    title: NonBlank
    summary: NonBlank
    content: NonBlank
    source_type: Literal["manual", "file", "run"]
    source_ref: NonBlank
    applicability: NonBlank
    supersedes_id: str | None = None


class WikiApproveParams(WikiIdParams):
    checks: ReviewChecks


class WikiQuarantineParams(WikiIdParams):
    reason: NonBlank


class WikiEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    project_id: str
    title: str
    summary: str
    content: str
    status: str
    version: int
    source_type: Literal["manual", "file", "run"]
    source_ref: str
    source_verified: bool
    applicability: str
    risk_flags: dict[str, bool]
    review: Review | None = None


class WikiEntryResult(BaseModel):
    entry: WikiEntry


class WikiListResult(BaseModel):
    entries: list[WikiEntry]


class WikiHistoryResult(BaseModel):
    versions: list[WikiEntry]


class SkillCandidateIdParams(ProjectParams):
    candidate_id: NonBlank


class SkillReviewParams(SkillCandidateIdParams):
    checks: ReviewChecks


class SkillQuarantineParams(SkillCandidateIdParams):
    reason: NonBlank


class SkillCandidate(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str
    title: str
    description: str
    status: str
    instructions: str
    applicability: str | None = None
    action: dict[str, Any] = Field(default_factory=dict)
    risk_flags: dict[str, bool] = Field(default_factory=dict)
    review: Review | None = None


class SkillCandidateResult(BaseModel):
    candidate: SkillCandidate


KNOWLEDGE_METHODS = {
    "memory.list": (MemoryScopeParams, MemoryListResult),
    "memory.propose": (MemoryProposalParams, MemoryResult),
    "memory.revise": (MemoryReviseParams, MemoryResult),
    "memory.approve": (MemoryReviewParams, MemoryResult),
    "memory.quarantine": (MemoryQuarantineParams, MemoryResult),
    "memory.history": (MemoryIdParams, MemoryHistoryResult),
    "wiki.list": (WikiListParams, WikiListResult),
    "wiki.get": (WikiIdParams, WikiEntryResult),
    "wiki.propose": (WikiProposeParams, WikiEntryResult),
    "wiki.approve": (WikiApproveParams, WikiEntryResult),
    "wiki.quarantine": (WikiQuarantineParams, WikiEntryResult),
    "wiki.history": (WikiIdParams, WikiHistoryResult),
    "skill_candidate.review": (SkillReviewParams, SkillCandidateResult),
    "skill_candidate.quarantine": (SkillQuarantineParams, SkillCandidateResult),
}
