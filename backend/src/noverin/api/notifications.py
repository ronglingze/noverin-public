from typing import Literal

from pydantic import BaseModel, TypeAdapter

from .operations import Approval, Artifact
from .protocol import RunEvent
from .workbench import RunStatus


class StreamEvent(BaseModel):
    event_id: str
    run_id: str
    conversation_id: str | None
    project_id: str
    type: Literal["assistant_delta", "reasoning_delta"]
    event_time: str
    version: Literal[1]
    step: int
    delta: str


class RunStatusEvent(BaseModel):
    run_id: str
    status: RunStatus
    conversation_id: str | None
    project_id: str


class ConversationUpdateEvent(BaseModel):
    conversation_id: str
    project_id: str | None = None
    title: str | None = None


NOTIFICATION_MODELS = {
    "agent.event": (RunEvent, StreamEvent),
    "run.status": (RunStatusEvent,),
    "conversation.updated": (ConversationUpdateEvent,),
    "approval.required": (Approval,),
    "approval.resolved": (Approval,),
    "artifact.created": (Artifact,),
}

NOTIFICATION_ADAPTERS = {
    name: TypeAdapter(models[0] if len(models) == 1 else models[0] | models[1])
    for name, models in NOTIFICATION_MODELS.items()
}
