from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_queue
from backend.auth import get_current_user
from backend.db import get_session
from backend.handlers import known_types
from backend.models import JobStatus
from backend.queue import JobQueue
from backend.schemas import (
    BulkRequest,
    BulkResult,
    JobCreate,
    JobList,
    JobLogList,
    JobLogOut,
    JobOut,
)
from backend.services.jobs import BULK_LIMIT
from backend.services import jobs as job_service

router = APIRouter(prefix="/jobs", tags=["jobs"], dependencies=[Depends(get_current_user)])


@router.post("", response_model=JobOut, status_code=status.HTTP_201_CREATED)
async def submit_job(
    body: JobCreate,
    response: Response,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> JobOut:
    if body.type not in known_types():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown job type '{body.type}'. Known types: {known_types()}",
        )

    job, created = await job_service.create_job(
        session,
        job_type=body.type,
        payload=body.payload,
        priority=body.priority,
        max_attempts=body.max_attempts,
        scheduled_at=body.scheduled_at,
        idempotency_key=body.idempotency_key,
    )

    if not created:
        # Idempotency key already used — return the original job untouched.
        response.status_code = status.HTTP_200_OK
        return JobOut.model_validate(job)

    if job.status == JobStatus.SCHEDULED.value and job.scheduled_at is not None:
        run_at_ms = int(job.scheduled_at.timestamp() * 1000)
        await queue.enqueue_at(str(job.id), job.priority, run_at_ms)
    else:
        await queue.enqueue_ready(str(job.id), job.priority)

    return JobOut.model_validate(job)


@router.get("", response_model=JobList)
async def list_jobs(
    status_filter: str | None = Query(default=None, alias="status"),
    type_filter: str | None = Query(default=None, alias="type"),
    archived: bool | None = Query(
        default=None,
        description="Triage state for dead letters. Omit for all jobs.",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> JobList:
    items, total = await job_service.list_jobs(
        session,
        status=status_filter,
        job_type=type_filter,
        archived=archived,
        limit=limit,
        offset=offset,
    )
    return JobList(
        items=[JobOut.model_validate(job) for job in items],
        total=total,
        limit=limit,
        offset=offset,
    )


# -- dead-letter bulk triage --------------------------------------------------
#
# Declared before /{job_id} so these literal paths are not swallowed by the UUID
# route. Every one is scoped server-side to status='failed', so no bulk call can
# reach a live job however the client phrases the request.


@router.post("/dead-letters/retry", response_model=BulkResult)
async def bulk_retry_dead_letters(
    body: BulkRequest,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> BulkResult:
    requeued = await job_service.bulk_retry(
        session, ids=body.ids, job_type=body.type, archived=body.archived
    )
    # Enqueue exactly the rows the UPDATE actually flipped, so a job that was no
    # longer failed by write time never reaches the ready set.
    for job_id, priority in requeued:
        await queue.enqueue_ready(str(job_id), priority)

    return BulkResult(affected=len(requeued), capped=len(requeued) == BULK_LIMIT)


@router.post("/dead-letters/archive", response_model=BulkResult)
async def bulk_archive_dead_letters(
    body: BulkRequest, session: AsyncSession = Depends(get_session)
) -> BulkResult:
    affected = await job_service.bulk_set_archived(
        session, archived=True, ids=body.ids, job_type=body.type
    )
    return BulkResult(affected=affected, capped=affected == BULK_LIMIT)


@router.post("/dead-letters/unarchive", response_model=BulkResult)
async def bulk_unarchive_dead_letters(
    body: BulkRequest, session: AsyncSession = Depends(get_session)
) -> BulkResult:
    affected = await job_service.bulk_set_archived(
        session, archived=False, ids=body.ids, job_type=body.type
    )
    return BulkResult(affected=affected, capped=affected == BULK_LIMIT)


@router.post("/dead-letters/purge", response_model=BulkResult)
async def purge_dead_letters(
    body: BulkRequest, session: AsyncSession = Depends(get_session)
) -> BulkResult:
    """Permanently delete archived dead letters — irreversible.

    Only reaches jobs that are failed AND already archived, so purging can never
    destroy a failure nobody has reviewed. The UI confirms before calling this.
    """
    affected = await job_service.purge_archived(
        session, ids=body.ids, job_type=body.type
    )
    return BulkResult(affected=affected, capped=affected == BULK_LIMIT)


@router.get("/{job_id}", response_model=JobOut)
async def get_job(
    job_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> JobOut:
    job = await job_service.get_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return JobOut.model_validate(job)


@router.post("/{job_id}/cancel", response_model=JobOut)
async def cancel_job(
    job_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> JobOut:
    existing = await job_service.get_job(session, job_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    job = await job_service.cancel_job(session, job_id)
    if job is None:
        # Already running or already finished — the status guard refused the write.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot cancel a job in status '{existing.status}'",
        )

    # Best-effort: if a worker already popped it, this is a no-op and the claim
    # itself will be refused by the status guard in mark_processing.
    await queue.remove(str(job.id), job.priority)
    return JobOut.model_validate(job)


@router.post("/{job_id}/retry", response_model=JobOut)
async def retry_job(
    job_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    queue: JobQueue = Depends(get_queue),
) -> JobOut:
    existing = await job_service.get_job(session, job_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    job = await job_service.retry_job(session, job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only failed jobs can be retried (this one is '{existing.status}')",
        )

    # Postgres first, then Redis: only the caller that won the status guard gets
    # here, so a double-click cannot enqueue the same job twice.
    await queue.enqueue_ready(str(job.id), job.priority)
    return JobOut.model_validate(job)


@router.get("/{job_id}/logs", response_model=JobLogList)
async def get_job_logs(
    job_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> JobLogList:
    job = await job_service.get_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    logs = await job_service.list_logs(session, job_id)
    return JobLogList(items=[JobLogOut.model_validate(log) for log in logs])
