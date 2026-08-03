from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import enforce_submission_rate_limit, get_queue
from backend.auth import get_current_user
from backend.config import settings
from backend.db import get_session
from backend.handlers import get_payload_model, known_types
from backend.logging_config import log_context
from backend.validation import PayloadTooDeep, PayloadTooLarge, check_payload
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

# API-side transitions are logged with the same field names the worker uses
# (`job_id`, `job_type`, `priority`), so one `job_id` query returns a job's whole
# history — created here, run there — instead of only the half the worker saw.
# The request middleware logs that a call happened; these log what it changed.
logger = logging.getLogger("ejobby.api.jobs")


def _validate_payload(job_type: str, payload: dict) -> None:
    """Reject a bad payload at submit rather than at execution.

    Validating here means the caller gets a 4xx explaining the problem. Leaving it
    to the handler means a job is created, claimed, run, and dead-lettered — and
    the caller only learns via polling that it failed.
    """
    try:
        check_payload(
            payload,
            max_bytes=settings.max_payload_bytes,
            max_nesting=settings.max_payload_depth,
        )
    except PayloadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)
        ) from exc
    except PayloadTooDeep as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    model = get_payload_model(job_type)
    if model is None:
        return  # type opted out of schema validation; limits above still applied
    try:
        model.model_validate(payload)
    except ValidationError as exc:
        # Surface field-level errors, not a generic "invalid payload".
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[
                {"field": ".".join(str(p) for p in err["loc"]), "error": err["msg"]}
                for err in exc.errors()
            ],
        ) from exc


def _bulk_fields(body: BulkRequest, affected: int) -> dict:
    """Bulk calls have no single job_id, so record scope and outcome instead.

    Ids are recorded as a count, not a list — a 1000-id purge would otherwise
    make one log line unreadable and bury the number that matters.
    """
    return {
        "affected": affected,
        "selection": "ids" if body.ids else "filter",
        "selected_ids": len(body.ids) if body.ids else None,
        "filter_type": body.type,
        "filter_archived": body.archived,
    }


@router.post(
    "",
    response_model=JobOut,
    status_code=status.HTTP_201_CREATED,
    # Only submission is rate limited — see enforce_submission_rate_limit.
    dependencies=[Depends(enforce_submission_rate_limit)],
)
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

    _validate_payload(body.type, body.payload)

    job, created = await job_service.create_job(
        session,
        job_type=body.type,
        payload=body.payload,
        priority=body.priority,
        max_attempts=body.max_attempts,
        scheduled_at=body.scheduled_at,
        idempotency_key=body.idempotency_key,
    )

    with log_context(job_id=str(job.id), job_type=job.type, priority=job.priority):
        if not created:
            # Idempotency key already used — return the original job untouched.
            logger.info(
                "job submission deduplicated",
                extra={"idempotency_key": body.idempotency_key},
            )
            response.status_code = status.HTTP_200_OK
            return JobOut.model_validate(job)

        if job.status == JobStatus.SCHEDULED.value and job.scheduled_at is not None:
            run_at_ms = int(job.scheduled_at.timestamp() * 1000)
            await queue.enqueue_at(str(job.id), job.priority, run_at_ms)
        else:
            await queue.enqueue_ready(str(job.id), job.priority)

        logger.info(
            "job created",
            extra={
                "job_status": job.status,
                "max_attempts": job.max_attempts,
                "scheduled_at": job.scheduled_at,
            },
        )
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

    logger.info("dead letters re-queued", extra=_bulk_fields(body, len(requeued)))
    return BulkResult(affected=len(requeued), capped=len(requeued) == BULK_LIMIT)


@router.post("/dead-letters/archive", response_model=BulkResult)
async def bulk_archive_dead_letters(
    body: BulkRequest, session: AsyncSession = Depends(get_session)
) -> BulkResult:
    affected = await job_service.bulk_set_archived(
        session, archived=True, ids=body.ids, job_type=body.type
    )
    logger.info("dead letters archived", extra=_bulk_fields(body, affected))
    return BulkResult(affected=affected, capped=affected == BULK_LIMIT)


@router.post("/dead-letters/unarchive", response_model=BulkResult)
async def bulk_unarchive_dead_letters(
    body: BulkRequest, session: AsyncSession = Depends(get_session)
) -> BulkResult:
    affected = await job_service.bulk_set_archived(
        session, archived=False, ids=body.ids, job_type=body.type
    )
    logger.info("dead letters unarchived", extra=_bulk_fields(body, affected))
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
    # WARNING, not INFO: this is the only irreversible operation in the API, so
    # it wants to stand out in an audit trail.
    logger.warning("dead letters purged", extra=_bulk_fields(body, affected))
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

    # Snapshot before the write: `existing` and the row returned by cancel_job are
    # the same identity-mapped object, so reading it afterwards yields the *new*
    # status and "previous_status" would report `cancelled`.
    previous_status = existing.status

    with log_context(job_id=str(job_id), job_type=existing.type):
        job = await job_service.cancel_job(session, job_id)
        if job is None:
            # Already running or already finished — the status guard refused the
            # write. Logged because "why didn't my cancel work" is a real
            # support question, and the answer is this status.
            logger.info("job cancel refused", extra={"job_status": previous_status})
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot cancel a job in status '{previous_status}'",
            )

        # Best-effort: if a worker already popped it, this is a no-op and the claim
        # itself will be refused by the status guard in mark_processing.
        await queue.remove(str(job.id), job.priority)
        logger.info("job cancelled", extra={"previous_status": previous_status})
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

    # Same identity-map caveat as cancel: read these before retry_job mutates the
    # object, or `previous_attempts` reports the reset value of 0.
    previous_status = existing.status
    previous_attempts = existing.attempts

    with log_context(job_id=str(job_id), job_type=existing.type):
        job = await job_service.retry_job(session, job_id)
        if job is None:
            logger.info("job retry refused", extra={"job_status": previous_status})
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Only failed jobs can be retried (this one is '{previous_status}')",
            )

        # Postgres first, then Redis: only the caller that won the status guard gets
        # here, so a double-click cannot enqueue the same job twice.
        await queue.enqueue_ready(str(job.id), job.priority)
        logger.info("job retried", extra={"previous_attempts": previous_attempts})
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
