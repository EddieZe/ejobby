"""Future-dated jobs must not run before their time.

The guarantee has two halves that fail differently: a scheduled job must stay out
of the ready set until it is due (or it runs early), and it must actually get
promoted once it is due (or it never runs at all).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from backend.models import Job, JobStatus
from backend.queue import now_ms
from backend.scheduler import tick
from backend.schemas import JobCreate
from backend.services import jobs as job_service


def _in(seconds: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


# -- submission ---------------------------------------------------------------


async def test_future_job_is_created_scheduled_not_pending(sessions):
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type="email",
            payload={"to": "a@b.com"},
            priority=0,
            max_attempts=3,
            scheduled_at=_in(3600),
            idempotency_key=None,
        )
    assert job.status == JobStatus.SCHEDULED.value


async def test_past_dated_job_runs_immediately(sessions):
    # "Scheduled for the past" means now, not never.
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type="email",
            payload={"to": "a@b.com"},
            priority=0,
            max_attempts=3,
            scheduled_at=_in(-3600),
            idempotency_key=None,
        )
    assert job.status == JobStatus.PENDING.value


# -- the actual guarantee -----------------------------------------------------


async def test_a_future_job_is_not_runnable(queue):
    await queue.enqueue_at(str(uuid.uuid4()), 0, now_ms() + 60_000)

    assert await queue.due_scheduled() == [], "a future job was already due"
    stats = await queue.stats()
    assert stats["ready"] == 0, "a future job reached the ready set"
    assert stats["scheduled"] == 1


async def test_a_job_becomes_due_once_its_time_passes(queue):
    job_id = str(uuid.uuid4())
    await queue.enqueue_at(job_id, 0, now_ms() - 1)

    due = await queue.due_scheduled()
    assert [j for j, _ in due] == [job_id]


async def test_scheduler_tick_leaves_future_jobs_alone(sessions, queue):
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type="email",
            payload={"to": "a@b.com"},
            priority=0,
            max_attempts=3,
            scheduled_at=_in(3600),
            idempotency_key=None,
        )
    await queue.enqueue_at(
        str(job.id), job.priority, int(job.scheduled_at.timestamp() * 1000)
    )

    promoted, _ = await tick(queue, sessions)

    assert promoted == 0
    assert (await queue.stats())["ready"] == 0
    async with sessions() as session:
        assert (await session.get(Job, job.id)).status == JobStatus.SCHEDULED.value


async def test_scheduler_tick_promotes_a_due_job(sessions, queue):
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type="email",
            payload={"to": "a@b.com"},
            priority=0,
            max_attempts=3,
            scheduled_at=_in(3600),
            idempotency_key=None,
        )
    # Same job, but its moment has arrived.
    await queue.enqueue_at(str(job.id), job.priority, now_ms() - 1)

    promoted, _ = await tick(queue, sessions)

    assert promoted == 1
    assert (await queue.stats())["ready"] == 1
    async with sessions() as session:
        assert (await session.get(Job, job.id)).status == JobStatus.PENDING.value


async def test_a_promoted_job_is_claimable(sessions, queue):
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type="email",
            payload={"to": "a@b.com"},
            priority=0,
            max_attempts=3,
            scheduled_at=_in(3600),
            idempotency_key=None,
        )
    await queue.enqueue_at(str(job.id), job.priority, now_ms() - 1)
    await tick(queue, sessions)

    claimed = await queue.claim()
    assert claimed is not None and claimed[0] == str(job.id)
    assert (await queue.stats())["processing"] == 1

    async with sessions() as session:
        assert await job_service.mark_processing(session, job.id) is not None


async def test_promotion_is_not_repeated(sessions, queue):
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type="email",
            payload={"to": "a@b.com"},
            priority=0,
            max_attempts=3,
            scheduled_at=_in(3600),
            idempotency_key=None,
        )
    await queue.enqueue_at(str(job.id), job.priority, now_ms() - 1)

    first, _ = await tick(queue, sessions)
    second, _ = await tick(queue, sessions)

    assert (first, second) == (1, 0), "the same job was promoted twice"
    assert (await queue.stats())["scheduled"] == 0


async def test_cancelling_a_scheduled_job_removes_it_from_the_queue(sessions, queue):
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type="email",
            payload={"to": "a@b.com"},
            priority=0,
            max_attempts=3,
            scheduled_at=_in(3600),
            idempotency_key=None,
        )
    await queue.enqueue_at(
        str(job.id), job.priority, int(job.scheduled_at.timestamp() * 1000)
    )

    async with sessions() as session:
        cancelled = await job_service.cancel_job(session, job.id)
    assert cancelled is not None
    await queue.remove(str(job.id), job.priority)

    assert (await queue.stats())["scheduled"] == 0, "a cancelled job stayed queued"
    promoted, _ = await tick(queue, sessions)
    assert promoted == 0


# -- timezone handling --------------------------------------------------------


def test_naive_scheduled_at_is_taken_as_utc():
    # <input type="datetime-local"> sends no offset. Before this was handled the
    # comparison against an aware "now" raised TypeError and returned a 500.
    body = JobCreate(type="email", scheduled_at="2030-01-01T12:00:00")
    assert body.scheduled_at.tzinfo is not None
    assert body.scheduled_at == datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)


def test_offset_aware_scheduled_at_is_preserved():
    body = JobCreate(type="email", scheduled_at="2030-01-01T12:00:00+02:00")
    assert body.scheduled_at.utcoffset() == timedelta(hours=2)


def test_scheduled_at_is_optional():
    assert JobCreate(type="email").scheduled_at is None
