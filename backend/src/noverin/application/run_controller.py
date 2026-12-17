import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

from ..api.protocol import RpcFault

logger = logging.getLogger(__name__)

_TRANSITIONS = {
    "pending": {"running", "cancelled", "interrupted"},
    "running": {"completed", "failed", "cancelled", "interrupted"},
}


class RunController:
    def __init__(self) -> None:
        self.running: dict[str, asyncio.Task] = {}
        self.stop_intents: dict[str, str] = {}

    def launch(self, run_id: str, execution: Coroutine[Any, Any, dict]) -> asyncio.Task:
        task = asyncio.create_task(execution)
        self.running[run_id] = task
        task.add_done_callback(lambda completed: self._finished(run_id, completed))
        return task

    def _finished(self, run_id: str, task: asyncio.Task) -> None:
        self.running.pop(run_id, None)
        if not task.cancelled() and (error := task.exception()) and not isinstance(error, RpcFault):
            logger.error("Run %s terminated outside normal lifecycle", run_id, exc_info=error)

    async def stop(self, run_id: str, status: str) -> None:
        task = self.running.get(run_id)
        if task and not task.done() and run_id not in self.stop_intents:
            self.stop_intents[run_id] = status
            task.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)

    def transition(self, run: dict, status: str, **fields) -> str:
        previous = run["status"]
        if status not in _TRANSITIONS.get(previous, ()):
            raise RuntimeError(f"Illegal run transition: {previous} -> {status}")
        run.update(status=status, **fields)
        return previous
