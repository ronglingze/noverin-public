"""Encode and restore the state stored by CheckpointRepository."""

from ..context.messages import model_tool_content
from ..tools.names import canonical_tool_name, rename_tool_message
from .models import RunState


def restore_state(checkpoint: dict) -> RunState:
    messages = []
    for message in checkpoint["model_messages"]:
        message = rename_tool_message(message, canonical_tool_name)
        if message.get("role") == "tool":
            message = {**message, "content": model_tool_content(message.get("name"), message.get("content"))}
        messages.append(message)
    return RunState(
        messages=messages,
        usage=dict(checkpoint["usage"]),
        next_step=int(checkpoint["next_step"]),
        plan_task_id=checkpoint.get("plan_task_id"),
        model_calls=int(checkpoint["model_calls"]),
    )

def checkpoint_state(
    state: RunState, workspace: dict, activated_tools: set[str], next_step: int,
    *, pending_calls: list[dict] | None = None, guard_step: int | None = None, final_text: str | None = None,
) -> dict:
    messages = state.messages
    if pending_calls:
        missing_result = (
            "[This checkpoint has no recorded result for this read. Repeat it only if needed.]"
            if guard_step is None else "[This tool call was not executed. Reassess whether it is still needed.]"
        )
        messages = [*messages, *(
            {
                "role": "tool", "name": call["name"], "tool_call_id": call["id"],
                "content": missing_result,
            }
            for call in pending_calls
        )]
    return {
        "model_messages": messages, "workspace": workspace, "usage": state.usage,
        "next_step": next_step, "plan_task_id": state.plan_task_id,
        "activated_tools": sorted(activated_tools), "model_calls": state.model_calls,
        **({"guard_step": guard_step} if guard_step is not None else {}),
        **({"final_text": final_text} if final_text is not None else {}),
    }
