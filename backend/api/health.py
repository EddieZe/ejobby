from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_queue
from backend.config import settings
from backend.db import get_session
from backend.models import Job, JobStatus
from backend.queue import JobQueue
from backend.schemas import (
    HealthResponse,
    QueueStats,
    WorkerInstance,
    WorkersStatus,
)

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health(
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> HealthResponse:
    """Unauthenticated liveness probe, plus queue depth and worker state.

    `status` reflects only this service's own dependencies. It deliberately does
    not flip to `degraded` when the worker fleet is down: this endpoint is what a
    load balancer probes, and pulling a healthy API out of rotation because the
    workers are unhealthy would take the whole system offline instead of half of
    it. Fleet health is reported as data — see `workers.stalled`.
    """
    db_ok = True
    failed = 0
    try:
        counts = await _status_counts(session)
        failed = counts.get(JobStatus.FAILED.value, 0)
    except Exception:
        db_ok = False

    redis_ok = await queue.ping()
    queue_stats = {"ready": 0, "scheduled": 0, "processing": 0}
    workers: list[dict] = []
    if redis_ok:
        queue_stats = await queue.stats()
        workers = await queue.alive_workers(settings.worker_stale_after)

    instances = [WorkerInstance(**worker) for worker in workers]

    return HealthResponse(
        status="ok" if db_ok and redis_ok else "degraded",
        db="ok" if db_ok else "error",
        redis="ok" if redis_ok else "error",
        queue=QueueStats(
            pending=queue_stats["ready"],
            scheduled=queue_stats["scheduled"],
            processing=queue_stats["processing"],
            failed=failed,
        ),
        workers=WorkersStatus(
            count=len(instances),
            capacity=sum(w.concurrency or 0 for w in instances),
            active=sum(w.active or 0 for w in instances),
            # The one diagnosis queue depth alone cannot make: a backlog with
            # nobody to work it, versus a backlog being worked through.
            stalled=bool(queue_stats["ready"] > 0 and not instances),
            instances=instances,
        ),
    )


async def _status_counts(session: AsyncSession) -> dict[str, int]:
    rows = await session.execute(select(Job.status, func.count()).group_by(Job.status))
    return {str(status): int(count) for status, count in rows.all()}
