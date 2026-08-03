from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from backend.auth import get_current_user
from backend.db import get_session
from backend.handlers import known_types
from backend.models import Job, JobStatus
from backend.schemas import DeadLetterCounts, StatsResponse
from backend.services import jobs as job_service

router = APIRouter(tags=["stats"], dependencies=[Depends(get_current_user)])


@router.get("/stats", response_model=StatsResponse)
async def get_stats(session: AsyncSession = Depends(get_session)) -> StatsResponse:
    """Aggregate counts for the dashboard cards and charts (FR-18).

    Separate from /health: that one is an unauthenticated liveness probe for
    orchestrators, this is application data behind auth.

    Every known status and type key is present even at zero. A client that had to
    handle missing buckets would see chart series appear and vanish as jobs drain,
    which shifts colours around and breaks "a colour means one thing".
    """
    by_status = await job_service.count_by(session, Job.status)
    by_type = await job_service.count_by(session, Job.type)
    dead_letters = await job_service.dead_letter_counts(session)
    watermark = await job_service.jobs_watermark(session)

    return StatsResponse(
        watermark=watermark,
        total=sum(by_status.values()),
        by_status={status.value: by_status.get(status.value, 0) for status in JobStatus},
        by_type={name: by_type.get(name, 0) for name in known_types()},
        # `unarchived` is the actionable number — the Failed card counts every
        # failure ever, which stops being useful once triage starts.
        dead_letters=DeadLetterCounts(**dead_letters),
    )
