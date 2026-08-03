"""Dead-letter triage: bulk retry, archive, purge.

The bulk writes are the dangerous ones — they touch many rows at once and one of
them deletes. These tests pin the scoping guarantees that keep them safe.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from backend.models import Job, JobStatus
from backend.services import jobs as job_service


async def _fail(sessions, job_id: uuid.UUID) -> None:
    async with sessions() as session:
        await job_service.mark_failed(session, job_id, {"message": "boom"})


async def _status(sessions, job_id: uuid.UUID) -> str | None:
    async with sessions() as session:
        job = await session.get(Job, job_id)
    return job.status if job else None


async def test_bulk_retry_requeues_only_failed_jobs(sessions, make_pending_job):
    failed = await make_pending_job()
    await _fail(sessions, failed)
    untouched = await make_pending_job()  # still pending

    async with sessions() as session:
        requeued = await job_service.bulk_retry(session)

    ids = {job_id for job_id, _ in requeued}
    assert ids == {failed}, "bulk retry reached a job that was not failed"
    assert await _status(sessions, untouched) == JobStatus.PENDING.value


async def test_bulk_retry_returns_rows_it_actually_flipped(sessions, make_pending_job):
    # The caller enqueues exactly this set, so it must not include rows that were
    # already re-queued by someone else.
    job_id = await make_pending_job()
    await _fail(sessions, job_id)

    async with sessions() as session:
        first = await job_service.bulk_retry(session)
    async with sessions() as session:
        second = await job_service.bulk_retry(session)

    assert len(first) == 1
    assert second == [], "a second bulk retry re-queued an already-pending job"


async def test_bulk_retry_clears_error_and_resets_attempts(sessions, make_pending_job):
    job_id = await make_pending_job()
    async with sessions() as session:
        await job_service.mark_processing(session, job_id)
        await job_service.mark_failed(session, job_id, {"message": "boom"})

    async with sessions() as session:
        await job_service.bulk_retry(session)

    async with sessions() as session:
        job = await session.get(Job, job_id)
    assert job.status == JobStatus.PENDING.value
    assert job.attempts == 0
    assert job.error is None
    assert job.archived_at is None


async def test_archiving_hides_from_the_review_queue(sessions, make_pending_job):
    job_id = await make_pending_job()
    await _fail(sessions, job_id)

    async with sessions() as session:
        assert await job_service.bulk_set_archived(session, archived=True) == 1

    async with sessions() as session:
        needs_review, _ = await job_service.list_jobs(
            session, status=JobStatus.FAILED.value, archived=False
        )
        archived, _ = await job_service.list_jobs(
            session, status=JobStatus.FAILED.value, archived=True
        )
    assert needs_review == []
    assert [j.id for j in archived] == [job_id]


async def test_archiving_is_reversible(sessions, make_pending_job):
    job_id = await make_pending_job()
    await _fail(sessions, job_id)

    async with sessions() as session:
        await job_service.bulk_set_archived(session, archived=True)
    async with sessions() as session:
        restored = await job_service.bulk_set_archived(session, archived=False)

    assert restored == 1
    async with sessions() as session:
        job = await session.get(Job, job_id)
    assert job.archived_at is None


async def test_retrying_an_archived_job_puts_it_back_in_play(
    sessions, make_pending_job
):
    job_id = await make_pending_job()
    await _fail(sessions, job_id)
    async with sessions() as session:
        await job_service.bulk_set_archived(session, archived=True)

    async with sessions() as session:
        requeued = await job_service.bulk_retry(session, archived=True)

    assert [j for j, _ in requeued] == [job_id]
    async with sessions() as session:
        job = await session.get(Job, job_id)
    assert job.archived_at is None, "a retried job must not stay triaged away"


# -- purge: the only destructive operation ------------------------------------


async def test_purge_cannot_touch_untriaged_failures(sessions, make_pending_job):
    job_id = await make_pending_job()
    await _fail(sessions, job_id)  # failed but never archived

    async with sessions() as session:
        deleted = await job_service.purge_archived(session)

    assert deleted == 0, "purge deleted a failure nobody had reviewed"
    assert await _status(sessions, job_id) == JobStatus.FAILED.value


async def test_purge_cannot_touch_live_jobs(sessions, make_pending_job):
    pending = await make_pending_job()
    completed = await make_pending_job()
    async with sessions() as session:
        await job_service.mark_completed(session, completed, {"ok": True})

    async with sessions() as session:
        # Even naming them explicitly must not delete them.
        deleted = await job_service.purge_archived(
            session, ids=[pending, completed]
        )

    assert deleted == 0
    assert await _status(sessions, pending) == JobStatus.PENDING.value
    assert await _status(sessions, completed) == JobStatus.COMPLETED.value


async def test_purge_deletes_archived_dead_letters(sessions, make_pending_job):
    job_id = await make_pending_job()
    await _fail(sessions, job_id)
    async with sessions() as session:
        await job_service.bulk_set_archived(session, archived=True)

    async with sessions() as session:
        deleted = await job_service.purge_archived(session)

    assert deleted == 1
    assert await _status(sessions, job_id) is None


async def test_bulk_actions_respect_an_explicit_selection(sessions, make_pending_job):
    keep = await make_pending_job()
    target = await make_pending_job()
    await _fail(sessions, keep)
    await _fail(sessions, target)

    async with sessions() as session:
        affected = await job_service.bulk_set_archived(
            session, archived=True, ids=[target]
        )

    assert affected == 1
    async with sessions() as session:
        rows = (await session.scalars(select(Job))).all()
    by_id = {row.id: row for row in rows}
    assert by_id[target].archived_at is not None
    assert by_id[keep].archived_at is None


async def test_dead_letter_counts_split_by_triage_state(sessions, make_pending_job):
    for _ in range(3):
        job_id = await make_pending_job()
        await _fail(sessions, job_id)
    async with sessions() as session:
        one = (await session.scalars(select(Job.id).limit(1))).all()
        await job_service.bulk_set_archived(session, archived=True, ids=list(one))

    async with sessions() as session:
        counts = await job_service.dead_letter_counts(session)

    assert counts == {"total": 3, "unarchived": 2}
