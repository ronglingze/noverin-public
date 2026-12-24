"""Keep spawn workers independent of the full model and benchmark imports."""

def _api_gate_process(directory, events, label):
    import asyncio
    import time

    from noverin.evals.api_gate import ProcessSharedApiGate

    async def run():
        gate = ProcessSharedApiGate(directory, concurrency=1)
        async with gate.request_slot():
            events.put(("start", label, time.monotonic()))
            await asyncio.sleep(0.15)
            events.put(("end", label, time.monotonic()))

    asyncio.run(run())


async def test_shared_api_gate_caps_concurrent_requests(tmp_path):
    import asyncio

    from noverin.evals.api_gate import ProcessSharedApiGate

    gate = ProcessSharedApiGate(tmp_path, concurrency=2)
    active = peak = 0

    async def request():
        nonlocal active, peak
        async with gate.request_slot():
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.03)
            active -= 1

    await asyncio.gather(*(request() for _ in range(6)))
    assert peak == 2
    assert gate.total_wait_seconds > 0


def test_shared_api_gate_coordinates_separate_worker_processes(tmp_path):
    import multiprocessing

    context = multiprocessing.get_context("spawn")
    events = context.Queue()
    workers = [context.Process(target=_api_gate_process, args=(str(tmp_path), events, label))
               for label in ("a", "b")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)
        assert worker.exitcode == 0

    intervals = {label: {} for label in ("a", "b")}
    for _ in range(4):
        event, label, stamp = events.get(timeout=5)
        intervals[label][event] = stamp
    ordered = sorted(intervals.values(), key=lambda row: row["start"])
    assert ordered[0]["end"] <= ordered[1]["start"]
