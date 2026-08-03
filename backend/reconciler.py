"""Rebuild the Redis queue from Postgres.

Redis is transport; Postgres is the source of truth. But nothing was making that
relationship real: if Redis lost data — a crash, a restart without a volume, or
just a failed `enqueue` after the row was already committed — the affected jobs
stayed `pending`/`scheduled` in Postgres and became invisible to every worker,
because claiming only ever reads `jobs:ready`.

This closes that gap. It answers one question: does every job Postgres calls
runnable have a Redis entry? Anything missing gets re-enqueued.

Safe to run repeatedly and from several workers at once:
  - it only enqueues ids absent from Redis, and
  - `ZADD` on an existing member updates its score rather than duplicating it,
so a race with a concurrent submit or another reconciler is harmless.
"""

from __future__ import annotations

import logging

from backend.models import JobStatus
from backend.queue import JobQueue
from backend.services import jobs as job_service
from backend.services.jobs import utcnow

logger = logging.getLogger("ejobby.reconciler")


async def reconcile(
    queue: JobQueue, session_factory, limit: int = 1000
) -> dict[str, int]:
    """Re-enqueue orphaned jobs. Returns counts of what it fixed."""
    queued = await queue.queued_ids()
    leased = await queue.leased_ids()

    requeued = 0
    rescheduled = 0
    unstuck = 0

    async with session_factory() as session:
        for job in await job_service.jobs_expecting_a_queue_entry(session, limit):
            if str(job.id) in queued:
                continue

            due_later = (
                job.scheduled_at is not None and job.scheduled_at > utcnow()
            )
            if due_later:
                # Keep the row honest about the wait: a job sitting in
                # jobs:scheduled must not report `pending`.
                if job.status == JobStatus.PENDING.value:
                    await job_service.demote_to_scheduled(session, job.id)
                await queue.enqueue_at(
                    str(job.id),
                    job.priority,
                    int(job.scheduled_at.timestamp() * 1000),
                )
                rescheduled += 1
            else:
                # THE INVARIANT: anything in jobs:ready must be `pending` in
                # Postgres, because the claim is guarded by
                # `WHERE status = 'pending'`. Enqueueing an overdue `scheduled`
                # job without promoting it first means every worker that claims
                # it is refused, acks, and drops it — and the next reconcile
                # re-enqueues it, forever. It never runs.
                if job.status == JobStatus.SCHEDULED.value:
                    await job_service.promote_scheduled(session, job.id)
                # A `pending` job mid-backoff kept its retry time only in Redis,
                # so that delay is unrecoverable here. Running it now is the
                # lesser evil against never running it at all.
                await queue.enqueue_ready(str(job.id), job.priority)
                requeued += 1

        # `processing` with no lease means both the worker and its lease are
        # gone — normally the scheduler reclaims via lease expiry, but if the
        # lease itself was lost there is nothing left to expire.
        for job in await job_service.jobs_marked_processing(session, limit):
            if str(job.id) in leased:
                continue
            if await job_service.reset_to_pending(session, job.id) is not None:
                await queue.enqueue_ready(str(job.id), job.priority)
                unstuck += 1

    total = requeued + rescheduled + unstuck
    if total:
        logger.warning(
            "reconciled %d orphaned job(s): %d re-queued, %d re-scheduled, "
            "%d recovered from a lost lease",
            total, requeued, rescheduled, unstuck,
        )

    return {
        "requeued": requeued,
        "rescheduled": rescheduled,
        "unstuck": unstuck,
        "total": total,
    }
