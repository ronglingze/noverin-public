from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, NoReturn

from .context.background import BackgroundCompaction
from .context.compaction import DEFAULT_HYBRID_COMPACTION_POLICY, CompactionPolicy
from .context.manager import ContextDecision, ContextManager, Summarizer
from .context.request import compact_recap, prepare_request
from .policy import FAILURE_GUIDANCE, BudgetDecision, RepeatedToolCallGuard, RunBudget, RuntimePolicyError, failure_instruction
from .state.checkpoint import checkpoint_state
from .state.models import RunState
from .state.recovery import CHECKPOINTABLE_READS
from .tools import ToolDispatcher, ToolResult
from .tools.desktop import DESKTOP_PREFIX, DESKTOP_READ_ONLY, DESKTOP_SKILLS_GET, desktop_tool
from .tools.names import model_tool_name, rename_tool_message
from .observability.events import RuntimeTrace
from ..llm.types import ModelGateway

RECAP_OUTPUT_TOKENS = 512
MAX_PARALLEL_READS = 4


class AgentRuntime:
    def __init__(
        self, *, model: ModelGateway, tools: ToolDispatcher, context: ContextManager, budget: RunBudget,
        provider: str, model_name: str, max_steps: int, summarize: Summarizer,
        trace: RuntimeTrace,
        load_desktop_skill: Callable[[], Awaitable[str]],
        configured_window: int | None = None,
        prepare_image: Callable[[list[dict], int], tuple[dict | None, int]] | None = None,
        desktop_pause_pending: Callable[[], bool] = lambda: False,
        desktop_pause_boundary: Callable[[], Awaitable[bool]] | None = None,
        background_compaction: bool | None = None,
        compaction_policy: CompactionPolicy = DEFAULT_HYBRID_COMPACTION_POLICY,
        parallel_tools: bool = True,
        stop_on_repeated_tool_calls: bool = True,
        recovery_prompt_rules: tuple[str, ...] = (),
        tool_episode_ended: Callable[[], bool] | None = None,
    ):
        self.model, self.tools, self.context_manager, self.run_budget = model, tools, context, budget
        self.provider, self.model_name, self.max_steps = provider, model_name, max_steps
        self.summarize = summarize
        self.trace = trace
        self.load_desktop_skill = load_desktop_skill
        self.configured_window, self.prepare_image = configured_window, prepare_image
        self.desktop_pause_pending, self.desktop_pause_boundary = desktop_pause_pending, desktop_pause_boundary
        self.parallel_tools = parallel_tools
        self.stop_on_repeated_tool_calls = stop_on_repeated_tool_calls
        self.recovery_prompt_rules = frozenset(recovery_prompt_rules).intersection(FAILURE_GUIDANCE)
        self.tool_episode_ended = tool_episode_ended
        self.compaction_policy = (compaction_policy if background_compaction is None else
                                  replace(compaction_policy, asynchronous=background_compaction))

    async def run(
        self, run: dict[str, Any], state: RunState, workspace_snapshot: dict,
        context_decision: ContextDecision | None = None,
    ) -> tuple[str, int]:
        background = (BackgroundCompaction(self.context_manager, self.compaction_policy)
                      if self.compaction_policy.enabled and self.compaction_policy.asynchronous else None)
        try:
            return await self._run(run, state, workspace_snapshot, context_decision, background)
        finally:
            if background is not None:
                await background.close()

    async def _run(
        self, run: dict[str, Any], state: RunState, workspace_snapshot: dict,
        context_decision: ContextDecision | None, background: BackgroundCompaction | None,
    ) -> tuple[str, int]:
        budget_warning_emitted = False
        desktop_instruction = None
        repeated_calls = RepeatedToolCallGuard()
        pending_guidance: str | None = None
        after_recovery = False
        unresolved_calls: set[tuple[str, str]] = set()
        # 每轮固定按“预算检查 → 上下文准备 → 模型调用 → 工具执行 → 检查点”推进。
        for steps in range(state.next_step, self.max_steps + 2):
            if self.desktop_pause_boundary and await self.desktop_pause_boundary():
                repeated_calls = RepeatedToolCallGuard()
                pending_guidance = None
                after_recovery = False
                state.messages.append({
                    "role": "system",
                    "content": "Desktop control resumed after manual takeover. Observe the current target window before "
                               "acting. Do not reuse old control references or repeat completed operations.",
                })
            step_limit_reached = steps > self.max_steps
            # Check before each request and again after usage arrives; a model
            # response can cross the limit even when the request was allowed.
            budget = await self._check_budget(run, state, steps)
            if budget.should_warn and not budget_warning_emitted:
                budget_warning_emitted = True
                await self._record_budget(run, steps, "run_budget_warning", budget)
            force_final = step_limit_reached or budget.should_finalize
            remaining = self.run_budget.remaining_tokens(budget.chargeable_tokens)
            if background is not None and (force_final or remaining is not None):
                await background.close()
            output_limit = None
            base_tools, extra_tools = ([], []) if force_final else self.tools.freeze(run["mode"])
            aliases: dict[str, str] = {}
            provider_tools = []
            for tool in extra_tools:
                function = tool["function"]
                name = function["name"]
                alias = model_tool_name(name)
                if alias in aliases and aliases[alias] != name:
                    raise RuntimeError("Colliding MCP tool names in the model catalog")
                aliases[alias] = name
                provider_tools.append(tool if alias == name else {**tool, "function": {
                    **function, "name": alias, "description": f"{name}: {function.get('description', '')}",
                }})
            desktop_tools = {
                name for tool in extra_tools if desktop_tool(name := tool["function"]["name"])
            }
            if desktop_tools and desktop_instruction is None:
                desktop_instruction = await self.load_desktop_skill()
            guidance, pending_guidance = pending_guidance, None
            instruction = desktop_instruction if desktop_tools else None
            if guidance and guidance in self.recovery_prompt_rules and not force_final:
                advice = failure_instruction(guidance)
                instruction = f"{instruction}\n{advice}" if instruction else advice
            context_started = time.perf_counter()
            use_recap = self.compaction_policy.enabled and force_final and remaining is not None
            if not use_recap:
                state.messages, request_messages, context, image = await prepare_request(
                    self.context_manager, state.messages, provider=self.provider, model_name=self.model_name,
                    tool_definitions=[*base_tools, *provider_tools], force_final=force_final, summarizer=self.summarize,
                    initial_context=context_decision if steps == state.next_step else None,
                    dynamic_instruction=instruction, after_recovery=after_recovery,
                    configured_window=self.configured_window, prepare_image=self.prepare_image,
                    background=background if not force_final and remaining is None else None,
                    policy=self.compaction_policy,
                )
                if remaining is not None:
                    required = context["prepared_input_tokens"] + context["reserved_output_tokens"] + RECAP_OUTPUT_TOKENS
                    if required >= remaining and not self.compaction_policy.enabled:
                        # Never use the lossy final recap in the no-compression profile.
                        await self._record_budget(run, steps, "run_budget_exceeded",
                                                  replace(budget, status="exceeded", reason="tokens"))
                        raise RuntimePolicyError("Remaining Run budget cannot fit the uncompressed request",
                                                 stop_reason="run_budget")
                    use_recap = required >= remaining
            if use_recap:
                assert remaining is not None
                if not force_final:
                    budget = replace(budget, status="finalizing", reason="tokens")
                force_final = True
                base_tools, extra_tools, provider_tools = [], [], []
                aliases.clear()
                window, reserve = self.context_manager.model_limits(self.provider, self.model_name, self.configured_window)
                output_limit = min(RECAP_OUTPUT_TOKENS, reserve)
                input_budget = min(remaining - output_limit - 1, window - reserve)
                if input_budget <= 0:
                    await self._stop_before_recap(run, steps, budget)
                messages = compact_recap(self.context_manager, state.messages, input_budget)
                try:
                    _, request_messages, context, image = await prepare_request(
                        self.context_manager, messages, provider=self.provider, model_name=self.model_name,
                        tool_definitions=[], force_final=True, summarizer=None, initial_context=None,
                        configured_window=self.configured_window, policy=self.compaction_policy,
                    )
                except ValueError:
                    await self._stop_before_recap(run, steps, budget)
                if context["prepared_input_tokens"] > input_budget:
                    await self._stop_before_recap(run, steps, budget)
                context["reserved_output_tokens"] = output_limit
            context_prepare_seconds = time.perf_counter() - context_started
            if budget.should_finalize:
                await self._record_budget(run, steps, "run_budget_finalizing", budget)
            if guidance and guidance in self.recovery_prompt_rules and not force_final:
                after_recovery = True
                await self.trace.record(
                    run, "tool_failure_guidance", step=steps, failure_kind=guidance, consecutive_rounds=2,
                )
            await self.trace.record(
                run, "context_prepared", step=steps, provider=self.provider, model=self.model_name,
                message=None, tool_call=None, tool_result=None, usage=None, context=context,
                context_prepare_seconds=context_prepare_seconds,
            )
            definitions = {item["function"]["name"]: item["function"] for item in (*base_tools, *extra_tools)}
            request_messages = [rename_tool_message(message, model_tool_name) for message in request_messages]
            await self.trace.model_request(
                run, steps, messages=request_messages, tools=[*base_tools, *provider_tools],
                provider=self.provider, model=self.model_name,
                checkpoint=checkpoint_state(state, workspace_snapshot, self.tools.activated_tools, steps),
            )
            on_text_delta, on_reasoning_delta = self.trace.delta_sinks(run, steps)
            reply = await self.model.complete(
                [*request_messages, image] if image else request_messages,
                provider_tools,
                base_tools,
                on_text_delta=on_text_delta,
                on_reasoning_delta=on_reasoning_delta,
                max_output_tokens=output_limit,
            )
            state.count_model_call(reply.usage)
            if step_limit_reached:
                reply = replace(reply, tool_calls=[])
            elif reply.tool_calls:
                calls = []
                for call in reply.tool_calls:
                    name = call["name"]
                    if name in aliases:
                        call = {**call, "name": aliases[name]}
                    elif model_tool_name(name) != name:
                        call = {**call, "argument_error": "Use the MCP tool name supplied in this model request."}
                    calls.append(call)
                reply = replace(reply, tool_calls=calls)
            state.append_reply(reply, provider=self.provider)
            reads_only = all(call["name"] in CHECKPOINTABLE_READS for call in reply.tool_calls)
            pause_pending = not force_final and self.desktop_pause_pending()
            final_text = None
            if not (reply.tool_calls or step_limit_reached or reply.truncated or pause_pending
                    or self.run_budget.evaluate(state.usage, state.model_calls).exceeded):
                final_text = reply.content or ""
            await self.trace.model_reply(
                run, steps, reply, provider=self.provider, model=self.model_name,
                checkpoint=checkpoint_state(
                    state, workspace_snapshot, self.tools.activated_tools, steps + 1,
                    pending_calls=[] if self.tool_episode_ended is not None and reply.truncated else reply.tool_calls,
                    guard_step=None if reads_only else steps, final_text=final_text,
                ),
            )
            await self._check_budget(run, state, steps, usage=reply.usage)
            # A bounded tool episode must never execute any part of a truncated reply.
            if self.tool_episode_ended is not None and reply.truncated:
                raise RuntimePolicyError("Model response was truncated", stop_reason="output_truncated")
            if step_limit_reached:
                break
            if not reply.tool_calls:
                if pause_pending:
                    continue
                if reply.truncated:
                    raise RuntimePolicyError("Model response was truncated", stop_reason="output_truncated")
                return reply.content or "", steps
            if force_final:
                raise RuntimePolicyError(
                    "Model attempted a tool call while the run budget was finalizing",
                    stop_reason="run_budget",
                )
            if (self.stop_on_repeated_tool_calls and not all(desktop_tool(call["name"]) for call in reply.tool_calls)
                    and not self.desktop_pause_pending()):
                repeated_calls.observe(reply.tool_calls)
            desktop_failed = False
            results = []
            read_batch = reads_only and len(reply.tool_calls) > 1
            parallel = self.parallel_tools and read_batch and self.tool_episode_ended is None
            episode_ended = False
            batch_started = time.perf_counter()
            if parallel:
                results = await self._parallel_reads(
                    run, state, steps, reply.tool_calls, workspace_snapshot, desktop_tools, definitions, unresolved_calls,
                )
            for index, call in enumerate(reply.tool_calls if not results else []):
                pending = reply.tool_calls[index + 1:]

                def boundary(message: dict, pending_calls: list[dict] = pending, step: int = steps) -> dict:
                    return checkpoint_state(
                        replace(state, messages=[*state.messages, message]), workspace_snapshot,
                        self.tools.activated_tools, step + 1, pending_calls=pending_calls,
                    )

                result = await self._execute_tool_call(
                    run, state, steps, call, desktop_tools, desktop_failed, definitions,
                    boundary if reads_only or not pending else None,
                    unresolved_calls,
                )
                results.append(result)
                if not result.success and desktop_tool(call["name"]) and call["name"] != DESKTOP_SKILLS_GET:
                    desktop_failed = True
                # A terminal or uncertain VM action must prevent later calls in the same reply.
                if self.tool_episode_ended is not None and self.tool_episode_ended():
                    episode_ended = True
                    break
            if len(results) == len(reply.tool_calls):
                await self.trace.record(
                    run, "tool_batch_completed", step=steps,
                    batch={"seconds": time.perf_counter() - batch_started, "calls": len(results),
                           "read_batch": read_batch, "parallel": parallel},
                )
            if episode_ended:
                return reply.content or "", steps
            failures = set()
            if not any(result.success for result in results):
                failures = {
                    (call["name"], result.error or "Tool failed")
                    for call, result in zip(reply.tool_calls, results, strict=True)
                }
            pending_guidance = repeated_calls.record_failures(
                {failure for failure in failures if not desktop_tool(failure[0])}
                if not self.desktop_pause_pending() else set(),
                allow_guidance=(
                    self.stop_on_repeated_tool_calls and not unresolved_calls
                    and not any(result.uncertain for result in results)
                    and not any(desktop_tool(name) for name, _ in failures)
                ),
            )
        raise RuntimePolicyError(
            f"Maximum step limit ({self.max_steps}) reached",
            stop_reason="max_steps",
        )

    async def _record_budget(
        self, run: dict[str, Any], step: int, kind: str, decision: BudgetDecision,
        *, usage: dict[str, int] | None = None,
    ) -> None:
        await self.trace.record(
            run, kind, step=step, message=None, tool_call=None, tool_result=None, usage=usage,
            **self.run_budget.event_fields(decision),
        )

    async def _stop_before_recap(self, run: dict, step: int, budget: BudgetDecision) -> NoReturn:
        await self._record_budget(run, step, "run_budget_exceeded", replace(budget, status="exceeded", reason="tokens"))
        raise RuntimePolicyError("Remaining Run budget cannot fit a final recap. See the run trace for recorded progress.",
                                 stop_reason="run_budget")

    async def _check_budget(
        self, run: dict[str, Any], state: RunState, step: int, *, usage: dict[str, int] | None = None,
    ) -> BudgetDecision:
        decision = self.run_budget.evaluate(state.usage, state.model_calls)
        if decision.exceeded:
            await self._record_budget(run, step, "run_budget_exceeded", decision, usage=usage)
            raise RuntimePolicyError(f"Run budget exceeded by {decision.reason}", stop_reason="run_budget")
        return decision

    async def _parallel_reads(
        self, run: dict, state: RunState, step: int, calls: list[dict], workspace: dict,
        desktop_tools: set[str], definitions: dict[str, dict], unresolved_calls: set[tuple[str, str]],
    ) -> list[ToolResult]:
        """Dispatch only independent workspace reads; commit in model call order."""
        semaphore = asyncio.Semaphore(MAX_PARALLEL_READS)

        async def read(call: dict) -> ToolResult:
            async with semaphore:
                return await self._dispatch_tool_call(
                    run, state, step, call, desktop_tools, False, definitions, unresolved_calls,
                )

        tasks = [asyncio.create_task(read(call)) for call in calls]
        results = []
        try:
            for index, (call, task) in enumerate(zip(calls, tasks, strict=True)):
                result = await task
                pending = calls[index + 1:]

                def boundary(message: dict, pending_calls: list[dict] = pending) -> dict:
                    return checkpoint_state(
                        replace(state, messages=[*state.messages, message]), workspace,
                        self.tools.activated_tools, step + 1, pending_calls=pending_calls,
                    )

                state.messages.append(await self.trace.tool_finished(
                    run, step, call, result, state.plan_task_id, boundary,
                ))
                results.append(result)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return results

    async def _execute_tool_call(
        self, run: dict[str, Any], state: RunState, step: int, call: dict[str, Any], desktop_tools: set[str],
        desktop_failed: bool, definitions: dict[str, dict], checkpoint: Callable[[dict], dict] | None,
        unresolved_calls: set[tuple[str, str]],
    ) -> ToolResult:
        tool = await self._dispatch_tool_call(
            run, state, step, call, desktop_tools, desktop_failed, definitions, unresolved_calls,
        )
        state.plan_task_id = tool.plan_task_id or state.plan_task_id
        state.messages.append(await self.trace.tool_finished(run, step, call, tool, state.plan_task_id, checkpoint))
        return tool

    async def _dispatch_tool_call(
        self, run: dict[str, Any], state: RunState, step: int, call: dict[str, Any], desktop_tools: set[str],
        desktop_failed: bool, definitions: dict[str, dict], unresolved_calls: set[tuple[str, str]],
    ) -> ToolResult:
        await self.trace.record(
            run,
            "tool_call",
            step=step,
            message=None,
            tool_call=call,
            tool_result=None,
            usage=None,
        )
        name = call["name"]
        identity = None if desktop_tool(name) or name in CHECKPOINTABLE_READS else (
            name, json.dumps(call.get("arguments"), sort_keys=True),
        )
        if self.desktop_pause_pending():
            tool = ToolResult("", False, "Not executed: desktop takeover requested. Reobserve after resuming.", 0)
        elif desktop_tool(name) and name not in desktop_tools:
            tool = ToolResult("", False, "Activate desktop tools with tool_search, then use them in the next step.", 0)
        elif desktop_failed and desktop_tool(name) and name.removeprefix(DESKTOP_PREFIX) not in DESKTOP_READ_ONLY:
            tool = ToolResult("", False, "Not executed: an earlier desktop call failed. Observe before acting again.", 0)
        elif identity is not None and identity in unresolved_calls:
            tool = ToolResult("", False, "Not executed: an identical call has an unresolved outcome. Verify it before acting again.", 0)
        else:
            if name == "execute_code":
                async def dispatch_child(child: dict) -> ToolResult:
                    await self.trace.record(run, "tool_call", step=step, message=None,
                                            tool_call=child, tool_result=None, usage=None)
                    if self.desktop_pause_pending():
                        result = ToolResult("", False, "Not executed: desktop takeover requested.", 0)
                    else:
                        result = await self.tools.dispatch(
                            run["id"], step, child, run["mode"], definitions=definitions,
                        )
                    await self.trace.tool_finished(run, step, child, result, state.plan_task_id, None, nested=True)
                    return result

                tool = await self.tools.dispatch(
                    run["id"], step, call, run["mode"], definitions=definitions, dispatch_child=dispatch_child,
                )
            else:
                tool = await self.tools.dispatch(run["id"], step, call, run["mode"], definitions=definitions)
            if tool.uncertain and identity is not None:
                unresolved_calls.add(identity)
        return tool
