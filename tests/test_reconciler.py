"""Reconciliation: Postgres is the source of truth, so rebuild Redis from it.

Each test deliberately orphans a job — commits it to Postgres with no Redis
entry, exactly as a Redis wipe or a failed enqueue leaves things — then asserts
it becomes runnable again.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from backend.models import Job, JobStatus
from backend.reconciler import reconcile
from backend.services import jobs as job_service


def _in(seconds: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


async def _orphan(sessions, *, scheduled_at=None, priority=0) -> Job:
    """A job Postgres thinks is runnable but that was never enqueued."""
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type="email",
            payload={"to": "orphan@test.com"},
            priority=priority,
            max_attempts=3,
            scheduled_at=scheduled_at,
            idempotency_key=None,
        )
    return job


async def test_pending_job_missing_from_redis_is_requeued(sessions, queue):
    job = await _orphan(sessions)
    assert (await queue.stats())["ready"] == 0, "precondition: not queued"

    result = await reconcile(queue, sessions)

    assert result["requeued"] == 1
    assert (await queue.stats())["ready"] == 1
    claimed = await queue.claim()
    assert claimed is not None and claimed[0] == str(job.id)


async def test_future_job_is_requeued_to_its_original_time_not_now(sessions, queue):
    job = await _orphan(sessions, scheduled_at=_in(3600))

    result = await reconcile(queue, sessions)

    assert result["rescheduled"] == 1
    stats = await queue.stats()
    assert stats["scheduled"] == 1
    assert stats["ready"] == 0, "a future job must not be made runnable early"
    assert await queue.due_scheduled() == []


async def test_overdue_scheduled_job_is_made_runnable(sessions, queue):
    # Its moment passed while the queue entry was missing.
    job = await _orphan(sessions, scheduled_at=_in(-60))

    result = await reconcile(queue, sessions)

    assert result["requeued"] == 1
    assert (await queue.stats())["ready"] == 1

    # Reaching jobs:ready is not enough — the claim is guarded by
    # `WHERE status = 'pending'`, so the status must have been promoted too.
    # The first version of this test stopped at the line above and missed a
    # livelock: the job was enqueued, refused by every worker, and re-enqueued
    # every reconcile pass forever.
    async with sessions() as session:
        refreshed = await session.get(Job, job.id)
    assert refreshed.status == JobStatus.PENDING.value, (
        "an overdue job in jobs:ready must be pending, or no worker can take it"
    )

    claimed = await queue.claim()
    assert claimed is not None and claimed[0] == str(job.id)
    async with sessions() as session:
        assert await job_service.mark_processing(session, job.id) is not None, (
            "worker was refused the job it had just been handed"
        )


async def test_overdue_scheduled_job_does_not_livelock(sessions, queue):
    """Regression: reconcile -> claim -> refuse -> reconcile -> ... forever.

    Reproduces the real incident by running the full cycle twice and asserting
    the job actually gets processed rather than bouncing.
    """
    job = await _orphan(sessions, scheduled_at=_in(-60))

    await reconcile(queue, sessions)
    claimed = await queue.claim()
    assert claimed is not None
    async with sessions() as session:
        accepted = await job_service.mark_processing(session, job.id)
    assert accepted is not None, "first cycle already dropped the job"

    # Second pass must find nothing to do: the job is legitimately in flight.
    second = await reconcile(queue, sessions)
    assert second["total"] == 0, "reconcile re-queued a job that is being worked"


async def test_pending_job_due_in_the_future_is_corrected_to_scheduled(
    sessions, queue
):
    """A `pending` row with a future run time is inconsistent: it is parked in
    jobs:scheduled, so reporting `pending` tells the operator it is imminent."""
    job = await _orphan(sessions, scheduled_at=_in(3600))
    async with sessions() as session:
        await session.execute(
            Job.__table__.update()
            .where(Job.__table__.c.id == job.id)
            .values(status=JobStatus.PENDING.value)
        )
        await session.commit()

    result = await reconcile(queue, sessions)

    assert result["rescheduled"] == 1
    async with sessions() as session:
        refreshed = await session.get(Job, job.id)
    assert refreshed.status == JobStatus.SCHEDULED.value
    assert (await queue.stats())["ready"] == 0


async def test_already_queued_jobs_are_left_alone(sessions, queue):
    job = await _orphan(sessions)
    await queue.enqueue_ready(str(job.id), job.priority)

    result = await reconcile(queue, sessions)

    assert result["total"] == 0, "reconcile touched a job that was already queued"
    assert (await queue.stats())["ready"] == 1


async def test_a_claimed_job_is_not_treated_as_orphaned(sessions, queue):
    """Mid-claim is not orphaned: the atomic claim already moved it to the
    processing set, so reconcile must see it there and leave it be."""
    job = await _orphan(sessions)
    await queue.enqueue_ready(str(job.id), job.priority)
    await queue.claim()
    async with sessions() as session:
        await job_service.mark_processing(session, job.id)

    result = await reconcile(queue, sessions)

    assert result["total"] == 0
    assert (await queue.stats())["processing"] == 1


async def test_processing_job_with_no_lease_is_recovered(sessions, queue):
    """If the lease itself was lost there is nothing left to expire, so the
    normal reclaim path can never fire and the job would hang forever."""
    job = await _orphan(sessions)
    async with sessions() as session:
        claimed = await job_service.mark_processing(session, job.id)
    assert claimed is not None
    # Note: never added to jobs:processing — the lease is gone.

    result = await reconcile(queue, sessions)

    assert result["unstuck"] == 1
    assert (await queue.stats())["ready"] == 1
    async with sessions() as session:
        refreshed = await session.get(Job, job.id)
    assert refreshed.status == JobStatus.PENDING.value
    assert refreshed.run_token is None, "the old run must be fenced off"


async def test_terminal_jobs_are_never_requeued(sessions, queue):
    completed = await _orphan(sessions)
    failed = await _orphan(sessions)
    cancelled = await _orphan(sessions)
    async with sessions() as session:
        await job_service.mark_completed(session, completed.id, {"ok": True})
        await job_service.mark_failed(session, failed.id, {"message": "boom"})
        await job_service.cancel_job(session, cancelled.id)

    result = await reconcile(queue, sessions)

    assert result["total"] == 0, "reconcile resurrected a terminal job"
    assert (await queue.stats())["ready"] == 0


async def test_reconcile_is_idempotent(sessions, queue):
    await _orphan(sessions)

    first = await reconcile(queue, sessions)
    second = await reconcile(queue, sessions)

    assert first["total"] == 1
    assert second["total"] == 0, "a second pass re-enqueued the same job"
    assert (await queue.stats())["ready"] == 1


async def test_reconcile_recovers_a_whole_wiped_queue(sessions, queue):
    jobs = [await _orphan(sessions, priority=i % 5) for i in range(12)]
    for job in jobs:
        await queue.enqueue_ready(str(job.id), job.priority)
    # Simulate the Redis loss that started all this.
    await queue.redis.flushdb()
    assert (await queue.stats())["ready"] == 0

    result = await reconcile(queue, sessions)

    assert result["total"] == 12
    assert (await queue.stats())["ready"] == 12

    drained = set()
    while (claimed := await queue.claim()) is not None:
        drained.add(claimed[0])
    assert drained == {str(j.id) for j in jobs}


async def test_reconcile_respects_the_batch_limit(sessions, queue):
    for _ in range(5):
        await _orphan(sessions)

    result = await reconcile(queue, sessions, limit=2)

    assert result["total"] == 2, "batch limit ignored"
    assert (await queue.stats())["ready"] == 2
