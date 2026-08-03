"""The worker's own behaviour, exercised directly rather than through a container.

This file exists because it was missing. `execute()` is the code path every job
takes, and it had no coverage — a whole-worker crash (`ExitStack` used inside an
`async with`) once passed a fully green suite, because nothing ever ran a job
through it.

Each test drives `execute()` or `runner_loop()` against the real Postgres and
Redis fixtures with a purpose-built handler, so the assertions are about the
worker's decisions, not about the sample job types.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from backend import worker
from backend.config import settings
from backend.handlers.base import _REGISTRY, JobContext, NonRetryableError
from backend.models import Job, JobLog, JobStatus, LogLevel
from backend.services import jobs as job_service
from sqlalchemy import select


@pytest.fixture
def handler():
    """Register a throwaway job type, and take it back out afterwards."""
    registered: list[str] = []

    def _register(fn, name: str | None = None) -> str:
        job_type = name or f"_test_{uuid.uuid4().hex[:8]}"
        _REGISTRY[job_type] = fn
        registered.append(job_type)
        return job_type

    yield _register

    for job_type in registered:
        _REGISTRY.pop(job_type, None)


@pytest.fixture
def make_job(sessions):
    async def _make(job_type: str, payload=None, max_attempts=3, priority=0) -> Job:
        async with sessions() as session:
            job, _ = await job_service.create_job(
                session,
                job_type=job_type,
                payload=payload or {},
                priority=priority,
                max_attempts=max_attempts,
                scheduled_at=None,
                idempotency_key=None,
            )
        return job

    return _make


async def _reload(sessions, job_id) -> Job:
    async with sessions() as session:
        return await session.get(Job, job_id)


# -- the happy path -----------------------------------------------------------


async def test_runs_the_handler_and_records_the_result(
    sessions, queue, handler, make_job
):
    seen: list[dict] = []

    async def ok(payload, ctx: JobContext):
        seen.append(payload)
        return {"echo": payload["value"]}

    job_type = handler(ok)
    job = await make_job(job_type, {"value": 42})
    await queue.enqueue_ready(str(job.id), job.priority)
    await queue.claim()

    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    assert seen == [{"value": 42}]
    refreshed = await _reload(sessions, job.id)
    assert refreshed.status == JobStatus.COMPLETED.value
    assert refreshed.result == {"echo": 42}
    assert refreshed.progress == 100
    assert refreshed.run_token is None, "the run token should be cleared on finish"
    assert (await queue.stats())["processing"] == 0, "lease was not released"


async def test_a_job_that_is_no_longer_pending_is_skipped(
    sessions, queue, handler, make_job
):
    """Cancelled between enqueue and claim: the handler must not run at all."""
    calls: list[int] = []

    async def should_not_run(payload, ctx):
        calls.append(1)
        return {}

    job_type = handler(should_not_run)
    job = await make_job(job_type)
    async with sessions() as session:
        await job_service.cancel_job(session, job.id)

    await queue.enqueue_ready(str(job.id), job.priority)
    await queue.claim()
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    assert calls == [], "handler ran on a cancelled job"
    assert (await _reload(sessions, job.id)).status == JobStatus.CANCELLED.value
    assert (await queue.stats())["processing"] == 0


async def test_unknown_job_type_fails_without_burning_retries(
    sessions, queue, make_job
):
    job = await make_job("_never_registered")

    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    refreshed = await _reload(sessions, job.id)
    assert refreshed.status == JobStatus.FAILED.value
    assert refreshed.error["type"] == "UnknownJobType"
    assert refreshed.error["retryable"] is False
    assert (await queue.stats())["scheduled"] == 0, "no retry should be scheduled"


# -- failure handling ---------------------------------------------------------


async def test_retryable_failure_is_scheduled_for_a_backoff_retry(
    sessions, queue, handler, make_job
):
    async def boom(payload, ctx):
        raise RuntimeError("transient")

    job = await make_job(handler(boom), max_attempts=3)
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    refreshed = await _reload(sessions, job.id)
    assert refreshed.status == JobStatus.PENDING.value, "should await another attempt"
    assert refreshed.attempts == 1
    assert refreshed.error["retryable"] is True
    assert refreshed.error["message"] == "transient"

    stats = await queue.stats()
    assert stats["scheduled"] == 1, "retry was not parked for its backoff delay"
    assert stats["ready"] == 0, "a backoff retry must not be runnable immediately"
    assert await queue.due_scheduled() == [], "retry is due before its delay elapsed"


async def test_non_retryable_failure_goes_straight_to_failed(
    sessions, queue, handler, make_job
):
    async def bad_payload(payload, ctx):
        raise NonRetryableError("missing 'to'")

    job = await make_job(handler(bad_payload), max_attempts=3)
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    refreshed = await _reload(sessions, job.id)
    assert refreshed.status == JobStatus.FAILED.value
    assert refreshed.attempts == 1, "should not have consumed all three attempts"
    assert refreshed.error["retryable"] is False
    assert (await queue.stats())["scheduled"] == 0


async def test_the_last_attempt_is_terminal(sessions, queue, handler, make_job):
    async def boom(payload, ctx):
        raise RuntimeError("still broken")

    job = await make_job(handler(boom), max_attempts=1)
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    refreshed = await _reload(sessions, job.id)
    assert refreshed.status == JobStatus.FAILED.value
    assert (await queue.stats())["scheduled"] == 0


async def test_a_timeout_is_recorded_as_such_and_retried(
    sessions, queue, handler, make_job, monkeypatch
):
    monkeypatch.setattr(settings, "job_timeout", 0.05)

    async def slow(payload, ctx):
        await asyncio.sleep(5)
        return {}

    job = await make_job(handler(slow), max_attempts=3)
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    refreshed = await _reload(sessions, job.id)
    assert refreshed.error["type"] == "JobTimeout"
    assert refreshed.error["retryable"] is True
    assert refreshed.status == JobStatus.PENDING.value


# -- fencing ------------------------------------------------------------------


async def test_a_result_is_discarded_if_the_job_was_reclaimed_mid_run(
    sessions, queue, handler, make_job
):
    """Forces the zombie race from inside the handler.

    The handler resets the job to pending — exactly what the scheduler does when
    a lease expires — and then returns a result. That result must be dropped,
    because the job now belongs to whoever picks it up next.
    """
    job_holder: dict[str, uuid.UUID] = {}

    async def steals_own_job(payload, ctx):
        async with sessions() as session:
            await job_service.reset_to_pending(session, job_holder["id"])
        return {"written_by": "zombie"}

    job = await make_job(handler(steals_own_job))
    job_holder["id"] = job.id

    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    refreshed = await _reload(sessions, job.id)
    assert refreshed.result is None, "a worker that lost the job still wrote its result"
    assert refreshed.status == JobStatus.PENDING.value


# -- progress and per-job logs ------------------------------------------------


async def test_progress_reported_by_the_handler_is_persisted(
    sessions, queue, handler, make_job, monkeypatch
):
    # Disable the write throttle so every report lands.
    monkeypatch.setattr(settings, "progress_update_interval", 0.0)
    observed: list[int] = []

    async def with_progress(payload, ctx: JobContext):
        for percent in (25, 50, 75):
            await ctx.report_progress(percent)
            observed.append((await _reload(sessions, job.id)).progress)
        return {}

    job = await make_job(handler(with_progress))
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    assert observed == [25, 50, 75]
    assert (await _reload(sessions, job.id)).progress == 100, "completion forces 100"


async def test_handler_logs_are_written_to_job_logs(
    sessions, queue, handler, make_job
):
    async def chatty(payload, ctx: JobContext):
        await ctx.log(LogLevel.INFO, "step one")
        await ctx.log(LogLevel.WARNING, "careful", {"n": 1})
        return {}

    job = await make_job(handler(chatty))
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    async with sessions() as session:
        rows = (
            await session.scalars(
                select(JobLog).where(JobLog.job_id == job.id).order_by(JobLog.id)
            )
        ).all()
    assert [(r.level, r.message) for r in rows] == [
        ("info", "step one"),
        ("warning", "careful"),
    ]
    assert rows[1].meta == {"n": 1}


async def test_a_failure_is_also_written_to_job_logs(
    sessions, queue, handler, make_job
):
    async def boom(payload, ctx):
        raise RuntimeError("exploded")

    job = await make_job(handler(boom))
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    async with sessions() as session:
        rows = (
            await session.scalars(select(JobLog).where(JobLog.job_id == job.id))
        ).all()
    assert any(r.level == "error" and "exploded" in r.message for r in rows)


# -- the runner loop ----------------------------------------------------------


async def test_runner_loop_exits_when_asked_and_claims_nothing(sessions, queue):
    stop = asyncio.Event()
    stop.set()

    await asyncio.wait_for(
        worker.runner_loop(queue, stop, "runner-test", sessions), timeout=5
    )
    assert (await queue.stats())["processing"] == 0


async def test_runner_loop_finishes_the_current_job_then_stops(
    sessions, queue, handler, make_job
):
    """Graceful shutdown: `stop` arriving mid-job must not abandon it, and must
    stop the runner from taking the next one."""
    started = asyncio.Event()
    ran: list[str] = []

    async def slow(payload, ctx):
        started.set()
        await asyncio.sleep(0.4)
        ran.append(payload["tag"])
        return {}

    job_type = handler(slow)
    first = await make_job(job_type, {"tag": "first"}, priority=10)
    second = await make_job(job_type, {"tag": "second"}, priority=1)
    await queue.enqueue_ready(str(first.id), first.priority)
    await queue.enqueue_ready(str(second.id), second.priority)

    stop = asyncio.Event()
    loop_task = asyncio.create_task(
        worker.runner_loop(queue, stop, "runner-test", sessions)
    )

    await asyncio.wait_for(started.wait(), timeout=5)
    stop.set()  # lands while the first job is still running
    await asyncio.wait_for(loop_task, timeout=10)

    assert ran == ["first"], "the in-flight job did not finish, or a second was taken"
    assert (await _reload(sessions, first.id)).status == JobStatus.COMPLETED.value
    assert (await _reload(sessions, second.id)).status == JobStatus.PENDING.value


async def test_runner_loop_survives_a_handler_that_raises(
    sessions, queue, handler, make_job
):
    """A crashing job must not take the runner down with it."""
    async def boom(payload, ctx):
        raise RuntimeError("nope")

    job = await make_job(handler(boom), max_attempts=1)
    await queue.enqueue_ready(str(job.id), job.priority)

    stop = asyncio.Event()
    loop_task = asyncio.create_task(
        worker.runner_loop(queue, stop, "runner-test", sessions)
    )
    await asyncio.sleep(0.5)
    assert not loop_task.done(), "runner exited because a job failed"

    stop.set()
    await asyncio.wait_for(loop_task, timeout=5)
    assert (await _reload(sessions, job.id)).status == JobStatus.FAILED.value
