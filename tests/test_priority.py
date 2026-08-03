"""Priority ordering — that higher-priority jobs are actually dequeued first.

`test_queue_scoring.py` covers the score arithmetic (which score sorts ahead of
which). That is necessary but not sufficient: it would still pass if the claim
popped from the wrong end, or if the worker ignored the queue order. These tests
assert the observable behaviour instead — the order jobs come out, and the order
a worker runs them in.
"""

from __future__ import annotations

import asyncio
import uuid

from backend import worker
from backend.queue import now_ms


async def _drain(queue) -> list[tuple[str, int]]:
    """Claim until empty, returning (job_id, priority) in delivery order."""
    claimed: list[tuple[str, int]] = []
    while (got := await queue.claim()) is not None:
        claimed.append(got)
    return claimed


# -- queue level ---------------------------------------------------------------


async def test_jobs_are_delivered_highest_priority_first(queue):
    # Enqueued deliberately out of order.
    for priority in (1, 9, 3, 7, 5):
        await queue.enqueue_ready(str(uuid.uuid4()), priority)

    order = [priority for _, priority in await _drain(queue)]

    assert order == [9, 7, 5, 3, 1], f"delivered in the wrong order: {order}"


async def test_equal_priorities_are_first_in_first_out(queue):
    ids = [str(uuid.uuid4()) for _ in range(5)]
    for offset, job_id in enumerate(ids):
        # Explicit, increasing enqueue times so the tie-break is unambiguous.
        await queue.redis.zadd(
            "jobs:ready",
            {f"{job_id}|0": -0 * 1e13 + (now_ms() + offset)},
        )

    order = [job_id for job_id, _ in await _drain(queue)]

    assert order == ids, "same-priority jobs did not come out oldest-first"


async def test_a_new_high_priority_job_overtakes_an_older_low_priority_one(queue):
    old_low = str(uuid.uuid4())
    await queue.enqueue_ready(old_low, 0)
    await asyncio.sleep(0.01)
    new_high = str(uuid.uuid4())
    await queue.enqueue_ready(new_high, 5)

    order = [job_id for job_id, _ in await _drain(queue)]

    assert order == [new_high, old_low], "age won over priority"


async def test_negative_priorities_sort_behind_the_default(queue):
    for priority in (0, -5, 2):
        await queue.enqueue_ready(str(uuid.uuid4()), priority)

    order = [priority for _, priority in await _drain(queue)]

    assert order == [2, 0, -5]


async def test_priority_order_holds_across_a_larger_backlog(queue):
    # Interleave so nothing passes by accident of insertion order.
    priorities = [(i * 7) % 11 for i in range(40)]
    for priority in priorities:
        await queue.enqueue_ready(str(uuid.uuid4()), priority)

    order = [priority for _, priority in await _drain(queue)]

    assert order == sorted(priorities, reverse=True)
    assert len(order) == 40, "jobs were lost while draining"


# -- worker level: the order jobs are actually executed in ---------------------


async def test_a_worker_executes_jobs_in_priority_order(sessions, queue, handler, make_job):
    """The end-to-end claim: what the queue orders, the worker runs in that order.

    A single runner (no concurrency) so execution order is deterministic.
    """
    executed: list[int] = []
    done = asyncio.Event()
    expected_count = 5

    async def record(payload, ctx):
        executed.append(payload["priority"])
        if len(executed) == expected_count:
            done.set()
        return {}

    job_type = handler(record)

    # Submitted low-to-high on purpose: insertion order is the opposite of the
    # order they must run in, so a queue that ignored priority would fail here.
    for priority in (1, 4, 2, 8, 6):
        job = await make_job(job_type, {"priority": priority}, priority=priority)
        await queue.enqueue_ready(str(job.id), job.priority)

    stop = asyncio.Event()
    loop_task = asyncio.create_task(
        worker.runner_loop(queue, stop, "runner-priority", sessions)
    )
    try:
        await asyncio.wait_for(done.wait(), timeout=20)
    finally:
        stop.set()
        await asyncio.wait_for(loop_task, timeout=10)

    assert executed == [8, 6, 4, 2, 1], f"worker ran them out of order: {executed}"
