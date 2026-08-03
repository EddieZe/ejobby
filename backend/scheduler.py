"""Scheduler tick: promote due jobs, reclaim dead workers' jobs.

Runs as a task inside each worker process. Multiple schedulers racing is safe —
every move is guarded by a Redis ZREM and a status-guarded UPDATE, so a job is
promoted exactly once no matter how many ticks see it.
"""

from __future__ import annotations

import asyncio
import logging

from backend.config import settings
from backend.db import SessionLocal
from backend.queue import PROCESSING_KEY, SCHEDULED_KEY, JobQueue
from backend.reconciler import reconcile
from backend.services import jobs as job_service

logger = logging.getLogger("ejobby.scheduler")


async def tick(queue: JobQueue, session_factory=None) -> tuple[int, int]:
    """One scheduler pass. `session_factory` defaults to the app's engine.

    Taking it as an argument rather than reaching for the module global is what
    lets this run against a test database — otherwise the tick always writes to
    whatever `backend.db` points at, no matter which session the caller is using.
    """
    sessions = session_factory or SessionLocal
    promoted = 0
    reclaimed = 0

    # Postgres is updated before the Redis move in both branches: if we die in
    # between, the job stays in its source set and the next tick redoes it.
    # The reverse order could leave a job runnable in Redis while Postgres still
    # says 'scheduled'/'processing', and the claim guard would drop it.
    async with sessions() as session:
        for job_id, priority in await queue.due_scheduled():
            await job_service.promote_scheduled(session, _uuid(job_id))
            if await queue.move_to_ready(SCHEDULED_KEY, job_id, priority):
                promoted += 1

        for job_id, priority in await queue.expired_leases():
            job = await job_service.reset_to_pending(session, _uuid(job_id))
            if await queue.move_to_ready(PROCESSING_KEY, job_id, priority):
                reclaimed += 1
                if job is not None:
                    logger.warning(
                        "reclaimed job %s from a dead worker (attempt not counted)",
                        job_id,
                    )

    return promoted, reclaimed


async def run_scheduler(
    queue: JobQueue, stop: asyncio.Event, session_factory=None
) -> None:
    """`session_factory` defaults to the app's engine; passing it lets the whole
    scheduler run against a test database, which is what end-to-end tests need."""
    sessions = session_factory or SessionLocal
    logger.info(
        "scheduler started (tick=%ss, reconcile=%ss)",
        settings.scheduler_tick_interval,
        settings.reconcile_interval,
    )
    ticks = 0
    ticks_per_reconcile = max(
        1, int(settings.reconcile_interval / settings.scheduler_tick_interval)
    )

    while not stop.is_set():
        try:
            await tick(queue, sessions)
        except Exception:
            logger.exception("scheduler tick failed")

        ticks += 1
        if ticks % ticks_per_reconcile == 0:
            try:
                await reconcile(queue, sessions, settings.reconcile_batch)
            except Exception:
                logger.exception("reconcile failed")
        try:
            await asyncio.wait_for(
                stop.wait(), timeout=settings.scheduler_tick_interval
            )
        except asyncio.TimeoutError:
            pass
    logger.info("scheduler stopped")


def _uuid(value: str):
    import uuid

    return uuid.UUID(value)
