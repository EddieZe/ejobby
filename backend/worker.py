"""Worker process: claim jobs from Redis, run their handler, persist the outcome.

Runs `WORKER_CONCURRENCY` runner tasks plus one scheduler task. Runners compete
for jobs — there is no assignment or coordination between them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Any

from backend.config import settings
from backend.db import SessionLocal, engine
from backend.handlers import JobContext, NonRetryableError, get_handler
from backend.logging_config import configure_logging, log_context
from backend.models import LogLevel
from backend.queue import JobQueue
from backend.reconciler import reconcile
from backend.scheduler import run_scheduler
from backend.services import jobs as job_service
from backend.validation import serialised_size

configure_logging(settings.log_level, settings.log_format)
logger = logging.getLogger("ejobby.worker")


def worker_identity() -> str:
    """Stable, human-readable id. In a container the hostname is the container id."""
    return f"{socket.gethostname()}:{os.getpid()}"


# Runners executing a job right now. A plain int is safe: one process, one event
# loop, and every mutation happens between awaits.
_active_jobs = 0


@contextlib.contextmanager
def _tracked_active():
    global _active_jobs
    _active_jobs += 1
    try:
        yield
    finally:
        _active_jobs -= 1


def active_jobs() -> int:
    return _active_jobs


async def run_worker_heartbeat(
    queue: JobQueue, worker_id: str, stop: asyncio.Event
) -> None:
    """Publish liveness so `/health` can distinguish 'busy' from 'nobody home'.

    A deep queue with zero workers and a deep queue with saturated workers look
    identical from queue depth alone, and they need opposite responses.
    """
    started_at = datetime.now(timezone.utc)

    async def beat() -> None:
        await queue.heartbeat_worker(
            worker_id,
            {
                "pid": os.getpid(),
                "hostname": socket.gethostname(),
                "concurrency": settings.worker_concurrency,
                "active": active_jobs(),
                "started_at": started_at.isoformat(),
            },
        )

    await beat()  # register immediately, don't wait a full interval
    while not stop.is_set():
        try:
            await asyncio.wait_for(
                stop.wait(), timeout=settings.worker_heartbeat_interval
            )
        except asyncio.TimeoutError:
            pass
        if stop.is_set():
            break
        try:
            await beat()
        except Exception:
            logger.warning("worker heartbeat failed", exc_info=True)


async def _heartbeat(queue: JobQueue, job_id: str, priority: int) -> None:
    """Extend the lease while a long job runs, so it is not reclaimed mid-flight."""
    interval = max(1.0, settings.lease_timeout / 3)
    while True:
        await asyncio.sleep(interval)
        await queue.extend_lease(job_id, priority)


async def execute(
    queue: JobQueue,
    job_id: str,
    priority: int,
    runner: str,
    session_factory=None,
) -> None:
    """Run one claimed job to completion.

    `session_factory` defaults to the app's engine; taking it as an argument is
    what lets this be exercised against a test database instead of only through
    a running container.
    """
    # Bound per asyncio task, so concurrent runners never see each other's job.
    with log_context(job_id=job_id, runner=runner, priority=priority), _tracked_active():
        await _execute(queue, job_id, priority, runner, session_factory or SessionLocal)


async def _execute(
    queue: JobQueue, job_id: str, priority: int, runner: str, sessions
) -> None:
    job_uuid = uuid.UUID(job_id)

    # AsyncExitStack, not ExitStack: everything in an `async with` must support
    # the async protocol. It still takes sync context managers via enter_context.
    async with sessions() as session, contextlib.AsyncExitStack() as stack:
        job = await job_service.mark_processing(session, job_uuid)
        if job is None:
            # Not pending any more: cancelled, or already claimed via a duplicate
            # delivery. Drop the lease and move on.
            logger.info("job no longer claimable, skipping")
            await queue.ack(job_id, priority)
            return

        # Fences every write below: if this job gets reclaimed while we are still
        # running, our token stops matching and our writes are dropped instead of
        # clobbering whoever picked it up.
        token = job.run_token

        handler = get_handler(job.type)
        if handler is None:
            await job_service.mark_failed(
                session,
                job_uuid,
                {"type": "UnknownJobType", "message": job.type, "retryable": False},
                run_token=token,
            )
            await queue.ack(job_id, priority)
            return

        # Type and attempt are only known once the row is claimed; widen the
        # context so everything below — including handler logs — carries them.
        stack.enter_context(
            log_context(
                job_type=job.type,
                attempt=job.attempts,
                max_attempts=job.max_attempts,
            )
        )
        logger.info("job started")

        last_progress_write = 0.0

        async def on_progress(percent: int) -> None:
            # Throttled: a 10k-item batch would otherwise issue 10k UPDATEs.
            nonlocal last_progress_write
            now = time.monotonic()
            if percent < 100 and now - last_progress_write < settings.progress_update_interval:
                return
            last_progress_write = now
            async with sessions() as progress_session:
                await job_service.update_progress(
                    progress_session, job_uuid, percent, run_token=token
                )

        async def on_log(
            level: LogLevel, message: str, meta: dict[str, Any] | None
        ) -> None:
            async with sessions() as log_session:
                await job_service.add_log(log_session, job_uuid, level, message, meta)

        ctx = JobContext(
            job_id=job_uuid,
            attempt=job.attempts,
            _on_progress=on_progress,
            _on_log=on_log,
        )

        beat = asyncio.create_task(_heartbeat(queue, job_id, priority))
        try:
            result = await asyncio.wait_for(
                handler(job.payload, ctx), timeout=settings.job_timeout
            )
            # A validated payload does not bound the result: a batch echoes every
            # item back. Refuse to store an oversized row rather than let one job
            # bloat the table — and treat it as non-retryable, since the handler
            # will produce the same oversized result next time.
            result_size = serialised_size(result)
            if result_size > settings.max_result_bytes:
                raise NonRetryableError(
                    f"result is {result_size} bytes, limit is "
                    f"{settings.max_result_bytes}"
                )
            owned = await job_service.mark_completed(
                session, job_uuid, result, run_token=token
            )
            if owned:
                logger.info("job completed")
            else:
                logger.warning(
                    "job was reclaimed while running; discarding our result")
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - every failure is a job outcome
            await _handle_failure(
                session, queue, job, job_uuid, priority, exc, runner, token
            )
        else:
            await queue.ack(job_id, priority)
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat


async def _handle_failure(
    session,
    queue: JobQueue,
    job,
    job_uuid: uuid.UUID,
    priority: int,
    exc: BaseException,
    runner: str,
    token: uuid.UUID | None,
) -> None:
    # A bad payload fails the same way every time, so retrying it just delays the
    # inevitable `failed` by the full backoff schedule. Timeouts and remote errors
    # are the opposite: the next attempt may well succeed.
    retryable = not isinstance(exc, NonRetryableError)

    if isinstance(exc, asyncio.TimeoutError):
        error = {
            "type": "JobTimeout",
            "message": f"exceeded {settings.job_timeout}s",
        }
    else:
        error = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": traceback.format_exc(limit=5),
        }
    error["attempt"] = job.attempts
    error["retryable"] = retryable

    await job_service.add_log(
        session,
        job_uuid,
        LogLevel.ERROR,
        error["message"],
        {"attempt": job.attempts, "retryable": retryable},
    )

    if retryable and job.attempts < job.max_attempts:
        delay = job_service.backoff_delay(job.attempts)
        # Postgres first, then Redis: the reverse could make the job runnable
        # while it still reads as 'processing', and the claim guard would drop it.
        owned = await job_service.mark_pending_for_retry(
            session, job_uuid, error, run_token=token
        )
        await queue.ack(str(job_uuid), priority)
        if not owned:
            # Reclaimed mid-run: it is already queued by the scheduler, and
            # re-queueing here would give it two entries in the ready set.
            logger.warning(
                "job was reclaimed while running; not scheduling our retry")
            return
        run_at = int((time.time() + delay) * 1000)
        await queue.enqueue_at(str(job_uuid), priority, run_at)
        logger.warning(
            "job failed, retrying", extra={"retry_in_s": round(delay, 1), "reason": error["message"]})
    else:
        await job_service.mark_failed(session, job_uuid, error, run_token=token)
        await queue.ack(str(job_uuid), priority)
        reason = (
            "not retryable" if not retryable else f"after {job.attempts} attempts"
        )
        logger.error(
            "job failed permanently", extra={"reason": reason, "detail": error["message"]})


async def runner_loop(
    queue: JobQueue, stop: asyncio.Event, name: str, session_factory=None
) -> None:
    logger.info("runner started", extra={"runner": name})
    while not stop.is_set():
        try:
            claimed = await queue.claim()
        except Exception:
            logger.exception("failed to claim")
            await asyncio.sleep(1.0)
            continue

        if claimed is None:
            # Nothing ready. Polling (rather than BZPOPMIN) keeps the claim
            # atomic; the cost is up to QUEUE_POLL_INTERVAL of pickup latency.
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=settings.queue_poll_interval
                )
            except asyncio.TimeoutError:
                pass
            continue

        job_id, priority = claimed
        try:
            await execute(queue, job_id, priority, name, session_factory)
        except Exception:
            logger.exception("runner crashed handling job")
            # Leave the lease in place: the scheduler will reclaim it.
    logger.info("runner stopped", extra={"runner": name})


async def wait_for_dependencies(queue: JobQueue, attempts: int = 30) -> None:
    """The worker may boot before Postgres/Redis (or before migrations) are ready."""
    from sqlalchemy import text

    for attempt in range(1, attempts + 1):
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1 FROM jobs LIMIT 1"))
            if await queue.ping():
                return
        except Exception as exc:
            logger.info("waiting for dependencies (%d/%d): %s", attempt, attempts, exc)
        await asyncio.sleep(2.0)
    raise RuntimeError("dependencies not ready")


async def main() -> None:
    queue = JobQueue.from_url()
    await wait_for_dependencies(queue)

    stop = asyncio.Event()

    def request_stop(signal_name: str) -> None:
        # Runners re-check `stop` only between jobs, so whatever is running now
        # runs to completion; no new work is claimed.
        logger.info(
            "shutdown requested, finishing in-flight jobs",
            extra={"signal": signal_name},
        )
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, request_stop, sig.name)

    worker_id = worker_identity()
    tasks = [
        asyncio.create_task(runner_loop(queue, stop, f"runner-{i + 1}"))
        for i in range(settings.worker_concurrency)
    ]
    tasks.append(asyncio.create_task(run_scheduler(queue, stop)))
    tasks.append(asyncio.create_task(run_worker_heartbeat(queue, worker_id, stop)))

    if settings.db_pool_size + settings.db_max_overflow < settings.worker_concurrency * 2:
        logger.warning(
            "DB pool (%d+%d) is smaller than 2 x WORKER_CONCURRENCY (%d); runners "
            "will queue on connections instead of doing work",
            settings.db_pool_size, settings.db_max_overflow,
            settings.worker_concurrency * 2,
        )

    # Before taking any work: if Redis lost state while we were down, Postgres
    # still knows what should be runnable. Rebuild from it, or those jobs stay
    # invisible forever.
    try:
        result = await reconcile(queue, SessionLocal, settings.reconcile_batch)
        logger.info("startup reconcile: %s", result)
    except Exception:
        logger.exception("startup reconcile failed")

    logger.info(
        "worker up",
        extra={"worker_id": worker_id, "runners": settings.worker_concurrency},
    )
    try:
        await asyncio.gather(*tasks)
    finally:
        # Leave the registry before closing the connection, so a clean shutdown
        # shows as "gone" rather than "stale" for the next 15s.
        with contextlib.suppress(Exception):
            await queue.deregister_worker(worker_id)
        await queue.close()
        await engine.dispose()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
