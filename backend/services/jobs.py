"""Job state transitions. Postgres is the source of truth; every transition here
is guarded so concurrent workers cannot both act on the same job.
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.models import Job, JobLog, JobStatus, LogLevel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def backoff_delay(attempts: int) -> float:
    """Seconds to wait before the next attempt, after `attempts` have failed.

    attempts=1 -> 30s, attempts=2 -> 120s, attempts=3 -> 480s (base=30, factor=4).
    Jitter keeps a batch of jobs that failed together from retrying in lockstep
    and hammering the same dependency at the same instant.
    """
    base = settings.retry_base_delay * (settings.retry_factor ** (attempts - 1))
    return base * random.uniform(0.8, 1.2)


async def create_job(
    session: AsyncSession,
    *,
    job_type: str,
    payload: dict[str, Any],
    priority: int,
    max_attempts: int,
    scheduled_at: datetime | None,
    idempotency_key: str | None,
) -> tuple[Job, bool]:
    """Create a job. Returns (job, created) — created=False means the idempotency
    key already existed and the original job is returned instead.
    """
    is_scheduled = scheduled_at is not None and scheduled_at > utcnow()
    values = {
        "id": uuid.uuid4(),
        "type": job_type,
        "payload": payload,
        "status": (JobStatus.SCHEDULED if is_scheduled else JobStatus.PENDING).value,
        "priority": priority,
        "max_attempts": max_attempts,
        "scheduled_at": scheduled_at,
        "idempotency_key": idempotency_key,
    }

    if idempotency_key is None:
        job = Job(**values)
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return job, True

    # ON CONFLICT DO NOTHING + re-select is race-free: two concurrent submissions
    # with the same key cannot both insert, and the loser reads the winner's row.
    stmt = (
        insert(Job).values(**values).on_conflict_do_nothing(index_elements=["idempotency_key"])
    ).returning(Job)
    result = await session.execute(stmt)
    row = result.scalar_one_or_none()
    await session.commit()

    if row is not None:
        return row, True

    existing = await session.scalar(
        select(Job).where(Job.idempotency_key == idempotency_key)
    )
    if existing is None:  # pragma: no cover - only if the row was deleted mid-flight
        raise RuntimeError("idempotency conflict but no existing job found")
    return existing, False


async def get_job(session: AsyncSession, job_id: uuid.UUID) -> Job | None:
    return await session.get(Job, job_id)


async def list_jobs(
    session: AsyncSession,
    *,
    status: str | None = None,
    job_type: str | None = None,
    archived: bool | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[Job], int]:
    filters = []
    if status:
        filters.append(Job.status == status)
    if job_type:
        filters.append(Job.type == job_type)
    if archived is True:
        filters.append(Job.archived_at.is_not(None))
    elif archived is False:
        filters.append(Job.archived_at.is_(None))

    total = await session.scalar(select(func.count()).select_from(Job).where(*filters))
    rows = await session.scalars(
        select(Job)
        .where(*filters)
        .order_by(Job.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(rows), int(total or 0)


def _owned_by(job_id: uuid.UUID, run_token: uuid.UUID | None):
    """Restrict a write to the worker that currently holds the job.

    Without this, a worker whose lease expired can still finish its handler and
    write a result over a job that has since been reclaimed and handed to
    somebody else. The token is reissued on every claim, so a stale one matches
    nothing.
    """
    clauses = [Job.id == job_id]
    if run_token is not None:
        clauses.append(Job.run_token == run_token)
    return clauses


async def mark_processing(session: AsyncSession, job_id: uuid.UUID) -> Job | None:
    """Claim a job in Postgres. Returns None if it was not still pending.

    The `WHERE status = 'pending'` guard makes this a compare-and-set: a job that
    was cancelled, or already claimed by another worker after a duplicate Redis
    delivery, updates zero rows and is skipped. A fresh `run_token` is minted
    here and fences every subsequent write for this run.
    """
    stmt = (
        update(Job)
        .where(Job.id == job_id, Job.status == JobStatus.PENDING.value)
        .values(
            status=JobStatus.PROCESSING.value,
            started_at=utcnow(),
            attempts=Job.attempts + 1,
            progress=0,
            run_token=uuid.uuid4(),
        )
        .returning(Job)
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    await session.commit()
    return job


async def mark_completed(
    session: AsyncSession,
    job_id: uuid.UUID,
    result: dict[str, Any],
    run_token: uuid.UUID | None = None,
) -> bool:
    outcome = await session.execute(
        update(Job)
        .where(*_owned_by(job_id, run_token))
        .values(
            status=JobStatus.COMPLETED.value,
            result=result,
            error=None,
            progress=100,
            completed_at=utcnow(),
            run_token=None,
        )
    )
    await session.commit()
    return outcome.rowcount > 0


async def mark_failed(
    session: AsyncSession,
    job_id: uuid.UUID,
    error: dict[str, Any],
    run_token: uuid.UUID | None = None,
) -> bool:
    outcome = await session.execute(
        update(Job)
        .where(*_owned_by(job_id, run_token))
        .values(
            status=JobStatus.FAILED.value,
            error=error,
            completed_at=utcnow(),
            run_token=None,
        )
    )
    await session.commit()
    return outcome.rowcount > 0


async def mark_pending_for_retry(
    session: AsyncSession,
    job_id: uuid.UUID,
    error: dict[str, Any],
    run_token: uuid.UUID | None = None,
) -> bool:
    """Back to pending for a delayed retry — not a terminal failure."""
    outcome = await session.execute(
        update(Job)
        .where(*_owned_by(job_id, run_token))
        .values(
            status=JobStatus.PENDING.value,
            error=error,
            started_at=None,
            run_token=None,
        )
    )
    await session.commit()
    return outcome.rowcount > 0


async def promote_scheduled(session: AsyncSession, job_id: uuid.UUID) -> bool:
    """scheduled -> pending, once the scheduled time has arrived."""
    result = await session.execute(
        update(Job)
        .where(Job.id == job_id, Job.status == JobStatus.SCHEDULED.value)
        .values(status=JobStatus.PENDING.value)
    )
    await session.commit()
    return result.rowcount > 0


async def demote_to_scheduled(session: AsyncSession, job_id: uuid.UUID) -> bool:
    """pending -> scheduled, for a job whose run time is still in the future.

    The inverse of promote_scheduled. Needed by reconciliation: a job parked in
    `jobs:scheduled` must not read as `pending`, or the dashboard claims it is
    about to run when it is hours away.
    """
    result = await session.execute(
        update(Job)
        .where(
            Job.id == job_id,
            Job.status == JobStatus.PENDING.value,
            Job.scheduled_at.is_not(None),
        )
        .values(status=JobStatus.SCHEDULED.value)
    )
    await session.commit()
    return result.rowcount > 0


async def reset_to_pending(session: AsyncSession, job_id: uuid.UUID) -> Job | None:
    """Return a reclaimed (crashed-worker) job to pending.

    `attempts` is deliberately not touched: a crash is infrastructure failure,
    not handler failure, and should not burn a retry. The decrement undoes the
    increment that mark_processing applied when the job was first claimed.

    Clearing `run_token` is what fences off the old worker: if it was merely
    wedged rather than dead, its writes no longer match anything.
    """
    stmt = (
        update(Job)
        .where(Job.id == job_id, Job.status == JobStatus.PROCESSING.value)
        .values(
            status=JobStatus.PENDING.value,
            started_at=None,
            attempts=func.greatest(Job.attempts - 1, 0),
            run_token=None,
        )
        .returning(Job)
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    await session.commit()
    return job


async def cancel_job(session: AsyncSession, job_id: uuid.UUID) -> Job | None:
    """pending/scheduled -> cancelled. Returns None if the job was not cancellable.

    The status guard is what makes this safe against a worker claiming the job at
    the same instant: both are compare-and-set on the same row, so exactly one
    wins. If the worker wins, this updates zero rows and the caller returns 409.
    """
    stmt = (
        update(Job)
        .where(
            Job.id == job_id,
            Job.status.in_([JobStatus.PENDING.value, JobStatus.SCHEDULED.value]),
        )
        .values(status=JobStatus.CANCELLED.value, completed_at=utcnow())
        .returning(Job)
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    await session.commit()
    return job


async def retry_job(session: AsyncSession, job_id: uuid.UUID) -> Job | None:
    """failed -> pending, with a fresh attempt budget.

    `attempts` resets to 0 rather than continuing from max_attempts: a manual
    retry is a deliberate "try this again", usually after the cause was fixed,
    so it should get the full budget. The previous error moves out of the way,
    but job_logs keeps the whole history.
    """
    stmt = (
        update(Job)
        .where(Job.id == job_id, Job.status == JobStatus.FAILED.value)
        .values(
            status=JobStatus.PENDING.value,
            attempts=0,
            error=None,
            result=None,
            progress=0,
            started_at=None,
            completed_at=None,
            run_token=None,
        )
        .returning(Job)
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    await session.commit()
    return job


# -- dead-letter triage -------------------------------------------------------
#
# The dead-letter queue is a *view* over failed jobs, not a second store. Copying
# rows into their own table would mean two places to keep in step, which is the
# same drift the run_token fencing exists to prevent.

BULK_LIMIT = 1000


def _dead_letter_filters(
    *, job_type: str | None, archived: bool | None, ids: list[uuid.UUID] | None
) -> list[Any]:
    filters: list[Any] = [Job.status == JobStatus.FAILED.value]
    if ids:
        filters.append(Job.id.in_(ids))
    if job_type:
        filters.append(Job.type == job_type)
    if archived is True:
        filters.append(Job.archived_at.is_not(None))
    elif archived is False:
        filters.append(Job.archived_at.is_(None))
    return filters


def _bounded(filters: list[Any]):
    """Cap a bulk write so one click cannot lock the whole table."""
    return Job.id.in_(select(Job.id).where(*filters).limit(BULK_LIMIT))


async def bulk_retry(
    session: AsyncSession,
    *,
    ids: list[uuid.UUID] | None = None,
    job_type: str | None = None,
    archived: bool | None = None,
) -> list[tuple[uuid.UUID, int]]:
    """Re-queue failed jobs. Returns (id, priority) for the rows actually flipped.

    The `status = 'failed'` guard is per row, so only jobs that really were failed
    at write time get re-queued — and the caller enqueues exactly that set, which
    is what stops a double-click putting a job in the ready set twice.
    Archiving is cleared: a retried job is live again, not triaged away.
    """
    filters = _dead_letter_filters(job_type=job_type, archived=archived, ids=ids)
    stmt = (
        update(Job)
        .where(_bounded(filters))
        .values(
            status=JobStatus.PENDING.value,
            attempts=0,
            error=None,
            result=None,
            progress=0,
            started_at=None,
            completed_at=None,
            run_token=None,
            archived_at=None,
        )
        .returning(Job.id, Job.priority)
        .execution_options(synchronize_session=False)
    )
    rows = (await session.execute(stmt)).all()
    await session.commit()
    return [(row[0], row[1]) for row in rows]


async def bulk_set_archived(
    session: AsyncSession,
    *,
    archived: bool,
    ids: list[uuid.UUID] | None = None,
    job_type: str | None = None,
) -> int:
    """Mark failed jobs reviewed (or put them back in the review queue)."""
    filters = _dead_letter_filters(
        job_type=job_type, archived=not archived, ids=ids
    )
    stmt = (
        update(Job)
        .where(_bounded(filters))
        .values(archived_at=utcnow() if archived else None)
        .execution_options(synchronize_session=False)
    )
    outcome = await session.execute(stmt)
    await session.commit()
    return outcome.rowcount


async def purge_archived(
    session: AsyncSession,
    *,
    ids: list[uuid.UUID] | None = None,
    job_type: str | None = None,
) -> int:
    """Permanently delete archived dead letters. Irreversible.

    Deliberately restricted to jobs that are BOTH failed and already archived, so
    a purge can never reach a job nobody has triaged, let alone a live one.
    job_logs rows go with them via ON DELETE CASCADE.
    """
    filters = _dead_letter_filters(job_type=job_type, archived=True, ids=ids)
    stmt = (
        delete(Job)
        .where(_bounded(filters))
        .execution_options(synchronize_session=False)
    )
    outcome = await session.execute(stmt)
    await session.commit()
    return outcome.rowcount


async def dead_letter_counts(session: AsyncSession) -> dict[str, int]:
    total = await session.scalar(
        select(func.count())
        .select_from(Job)
        .where(Job.status == JobStatus.FAILED.value)
    )
    unarchived = await session.scalar(
        select(func.count())
        .select_from(Job)
        .where(Job.status == JobStatus.FAILED.value, Job.archived_at.is_(None))
    )
    return {"total": int(total or 0), "unarchived": int(unarchived or 0)}


async def jobs_expecting_a_queue_entry(
    session: AsyncSession, limit: int = 1000
) -> list[Job]:
    """Jobs Postgres considers runnable, oldest first.

    `pending` and `scheduled` both mean "will run"; if Redis has no entry for
    one, nothing will ever claim it.
    """
    rows = await session.scalars(
        select(Job)
        .where(Job.status.in_([JobStatus.PENDING.value, JobStatus.SCHEDULED.value]))
        .order_by(Job.created_at)
        .limit(limit)
    )
    return list(rows)


async def jobs_marked_processing(
    session: AsyncSession, limit: int = 1000
) -> list[Job]:
    rows = await session.scalars(
        select(Job)
        .where(Job.status == JobStatus.PROCESSING.value)
        .order_by(Job.started_at)
        .limit(limit)
    )
    return list(rows)


async def list_logs(
    session: AsyncSession, job_id: uuid.UUID, limit: int = 200
) -> list[JobLog]:
    rows = await session.scalars(
        select(JobLog)
        .where(JobLog.job_id == job_id)
        .order_by(JobLog.created_at, JobLog.id)
        .limit(limit)
    )
    return list(rows)


async def update_progress(
    session: AsyncSession,
    job_id: uuid.UUID,
    percent: int,
    run_token: uuid.UUID | None = None,
) -> None:
    await session.execute(
        update(Job).where(*_owned_by(job_id, run_token)).values(progress=percent)
    )
    await session.commit()


async def add_log(
    session: AsyncSession,
    job_id: uuid.UUID,
    level: LogLevel,
    message: str,
    meta: dict[str, Any] | None = None,
) -> None:
    session.add(JobLog(job_id=job_id, level=level.value, message=message, meta=meta))
    await session.commit()


async def jobs_watermark(session: AsyncSession) -> datetime | None:
    """The most recent write to any job.

    Paired with the total row count this is a change detector for the whole
    table: any UPDATE bumps `updated_at` (the column carries `onupdate`), an
    INSERT bumps both, and a DELETE moves the count. Clients use it to skip
    re-fetching the job list when nothing has actually changed.

    Deliberately not the status counts — a batch job's progress advancing, or one
    job entering `processing` as another leaves, changes the list while leaving
    every count identical.
    """
    return await session.scalar(select(func.max(Job.updated_at)))


async def count_by(session: AsyncSession, column: Any) -> dict[str, int]:
    rows = await session.execute(select(column, func.count()).group_by(column))
    return {str(key): int(count) for key, count in rows.all()}
