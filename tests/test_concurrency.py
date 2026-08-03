"""Concurrency properties, exercised against real Postgres and Redis.

Every claim the design makes about races gets a test here. These are the tests
that would catch a non-atomic claim or a missing status guard — the unit tests
cannot, because they never run two things at once.
"""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import select

from backend.models import Job, JobStatus
from backend.queue import SCHEDULED_KEY, now_ms
from backend.services import jobs as job_service

# -- Redis-level: the claim must be atomic ------------------------------------


async def test_concurrent_claims_never_deliver_a_job_twice(queue):
    job_ids = [str(uuid.uuid4()) for _ in range(60)]
    for job_id in job_ids:
        await queue.enqueue_ready(job_id, 0)

    claimed: list[str] = []

    async def runner() -> None:
        while True:
            got = await queue.claim()
            if got is None:
                return
            claimed.append(got[0])

    await asyncio.gather(*[runner() for _ in range(8)])

    assert len(claimed) == len(job_ids), "some jobs were lost"
    assert len(set(claimed)) == len(claimed), "a job was delivered to two workers"
    assert set(claimed) == set(job_ids)


async def test_claimed_jobs_hold_a_lease(queue):
    await queue.enqueue_ready(str(uuid.uuid4()), 0)
    await queue.claim()

    stats = await queue.stats()
    assert stats["ready"] == 0
    assert stats["processing"] == 1, "claim must leave a lease behind for recovery"


async def test_concurrent_promotions_move_a_job_once(queue):
    # Every worker runs a scheduler, so N of them see the same due job at once.
    job_id = str(uuid.uuid4())
    await queue.enqueue_at(job_id, 0, now_ms() - 1000)

    results = await asyncio.gather(
        *[queue.move_to_ready(SCHEDULED_KEY, job_id, 0) for _ in range(10)]
    )

    assert sum(results) == 1, "the same job was promoted more than once"
    assert (await queue.stats())["ready"] == 1


# -- Postgres-level: status guards must be compare-and-set --------------------


async def test_only_one_worker_can_mark_a_job_processing(sessions, make_pending_job):
    job_id = await make_pending_job()

    async def claim():
        async with sessions() as session:
            return await job_service.mark_processing(session, job_id)

    results = await asyncio.gather(*[claim() for _ in range(10)])
    winners = [r for r in results if r is not None]

    assert len(winners) == 1, f"{len(winners)} workers claimed the same job"

    async with sessions() as session:
        job = await session.get(Job, job_id)
    assert job.attempts == 1, "attempts must be incremented exactly once"


async def test_cancel_and_claim_cannot_both_win(sessions, make_pending_job):
    # Run the race repeatedly — a missing guard shows up intermittently.
    for _ in range(15):
        job_id = await make_pending_job()

        async def do_cancel():
            async with sessions() as session:
                return await job_service.cancel_job(session, job_id)

        async def do_claim():
            async with sessions() as session:
                return await job_service.mark_processing(session, job_id)

        cancelled, claimed = await asyncio.gather(do_cancel(), do_claim())

        assert (cancelled is None) != (claimed is None), (
            "cancel and claim both succeeded on the same job"
        )

        async with sessions() as session:
            job = await session.get(Job, job_id)
        expected = (
            JobStatus.CANCELLED.value if cancelled else JobStatus.PROCESSING.value
        )
        assert job.status == expected


async def test_concurrent_idempotent_submissions_create_one_job(sessions):
    key = f"race-{uuid.uuid4().hex}"

    async def submit():
        async with sessions() as session:
            return await job_service.create_job(
                session,
                job_type="email",
                payload={"to": "a@b.com"},
                priority=0,
                max_attempts=3,
                scheduled_at=None,
                idempotency_key=key,
            )

    results = await asyncio.gather(*[submit() for _ in range(8)])

    created = [job for job, was_created in results if was_created]
    assert len(created) == 1, f"{len(created)} submissions claimed to have created it"

    ids = {str(job.id) for job, _ in results}
    assert len(ids) == 1, "callers disagreed about which job the key maps to"

    async with sessions() as session:
        rows = (
            await session.scalars(select(Job).where(Job.idempotency_key == key))
        ).all()
    assert len(rows) == 1


async def test_only_one_caller_can_retry_a_failed_job(sessions, make_pending_job):
    job_id = await make_pending_job()
    async with sessions() as session:
        await job_service.mark_failed(session, job_id, {"message": "boom"})

    async def retry():
        async with sessions() as session:
            return await job_service.retry_job(session, job_id)

    results = await asyncio.gather(*[retry() for _ in range(8)])
    winners = [r for r in results if r is not None]

    # More than one winner would enqueue the same job several times.
    assert len(winners) == 1, f"{len(winners)} retries were accepted"


# -- The zombie worker --------------------------------------------------------


async def test_a_reclaimed_job_cannot_be_completed_by_the_old_worker(
    sessions, make_pending_job
):
    """A worker whose lease expired must not be able to write a result.

    The worker may be alive but wedged (GC pause, network partition to Redis) so
    its heartbeat lapsed and the scheduler handed the job to someone else. If the
    old worker then finishes, its write must be rejected — otherwise it marks the
    job complete while a second worker is still running it.
    """
    job_id = await make_pending_job()

    async with sessions() as session:
        zombie = await job_service.mark_processing(session, job_id)
    assert zombie is not None

    # Lease expires; the scheduler hands the job back to the ready set.
    async with sessions() as session:
        await job_service.reset_to_pending(session, job_id)

    async with sessions() as session:
        current = await job_service.mark_processing(session, job_id)
    assert current is not None, "the reclaimed job should be claimable again"

    # The zombie finally finishes and tries to record its result.
    async with sessions() as session:
        await job_service.mark_completed(
            session, job_id, {"written_by": "zombie"}, run_token=zombie.run_token
        )

    async with sessions() as session:
        job = await session.get(Job, job_id)

    assert job.result != {"written_by": "zombie"}, (
        "a worker that lost its lease overwrote the live worker's job"
    )
    assert job.status == JobStatus.PROCESSING.value, (
        "the job should still belong to the current worker"
    )
