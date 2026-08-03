from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_queue
from backend.db import get_session
from backend.models import Job, JobStatus
from backend.queue import JobQueue
from backend.schemas import HealthResponse, QueueStats

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health(
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> HealthResponse:
    """Unauthenticated liveness probe. Dashboard data belongs on /stats."""
    db_ok = True
    failed = 0
    try:
        counts = await _status_counts(session)
        failed = counts.get(JobStatus.FAILED.value, 0)
    except Exception:
        db_ok = False

    redis_ok = await queue.ping()
    queue_stats = {"ready": 0, "scheduled": 0, "processing": 0}
    if redis_ok:
        queue_stats = await queue.stats()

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
    )


async def _status_counts(session: AsyncSession) -> dict[str, int]:
    from sqlalchemy import func

    rows = await session.execute(
        select(Job.status, func.count()).group_by(Job.status)
    )
    return {str(status): int(count) for status, count in rows.all()}
