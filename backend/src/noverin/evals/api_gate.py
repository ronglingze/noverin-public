"""Evaluation-only process-shared API request gate for local Worker pools."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from collections.abc import AsyncIterator

from filelock import FileLock, Timeout


class ProcessSharedApiGate:
    """Limit concurrent provider requests across independent task processes.

    OS locks release a slot automatically when its Worker exits.
    """

    def __init__(self, directory: str | Path, concurrency: int):
        if concurrency < 1:
            raise ValueError("API concurrency must be positive")
        self.directory = Path(directory)
        self.concurrency = concurrency
        self.directory.mkdir(parents=True, exist_ok=True)
        self.total_wait_seconds = 0.0

    @asynccontextmanager
    async def request_slot(self) -> AsyncIterator[float]:
        started = time.perf_counter()
        lock = None
        while lock is None:
            for slot in range(self.concurrency):
                candidate = FileLock(self.directory / f"slot-{slot:02d}.lock")
                try:
                    candidate.acquire(timeout=0)
                except Timeout:
                    continue
                lock = candidate
                break
            if lock is None:
                await asyncio.sleep(0.025)

        waited = time.perf_counter() - started
        self.total_wait_seconds += waited
        try:
            yield waited
        finally:
            lock.release()
