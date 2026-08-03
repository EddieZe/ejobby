"""The change-detector the UI uses to skip redundant job-list fetches.

The whole optimisation rests on one assumption: every write to a job moves
`jobs.updated_at`. If that is ever false the UI silently stops refreshing, which
is far worse than an extra request — so it is pinned here rather than assumed.

Status counts deliberately are NOT the signal: progress advancing, or one job
entering `processing` as another leaves, changes the list while leaving every
count identical.
"""

from __future__ import annotations

import asyncio

from backend.models import Job, JobStatus
from backend.services import jobs as job_service


async def _watermark(sessions):
    async with sessions() as session:
        return await job_service.jobs_watermark(session)


async def _make(sessions, **kw) -> Job:
    async with sessions() as session:
        job, _ = await job_service.create_job(
            session,
            job_type=kw.get("job_type", "email"),
            payload={"to": "a@b.com"},
            priority=0,
            max_attempts=3,
            scheduled_at=None,
            idempotency_key=None,
        )
    return job


async def test_watermark_is_none_on_an_empty_table(sessions):
    assert await _watermark(sessions) is None


async def test_inserting_a_job_moves_the_watermark(sessions):
    before = await _watermark(sessions)
    await _make(sessions)
    assert await _watermark(sessions) != before


async def test_a_progress_write_moves_the_watermark(sessions):
    """The case a status-count comparison would miss entirely."""
    job = await _make(sessions)
    async with sessions() as session:
        await job_service.mark_processing(session, job.id)

    before = await _watermark(sessions)
    await asyncio.sleep(0.01)  # keep the two timestamps distinguishable
    async with sessions() as session:
        await job_service.update_progress(session, job.id, 50)

    assert await _watermark(sessions) > before, (
        "progress advanced without bumping updated_at — the UI would freeze"
    )


async def test_every_state_transition_moves_the_watermark(sessions):
    """onupdate must fire for Core `update()` statements, not just ORM flushes."""
    transitions = []

    job = await _make(sessions)
    async with sessions() as session:
        await job_service.mark_processing(session, job.id)
    transitions.append(("mark_processing", await _watermark(sessions)))

    await asyncio.sleep(0.01)
    async with sessions() as session:
        await job_service.mark_failed(session, job.id, {"message": "boom"})
    transitions.append(("mark_failed", await _watermark(sessions)))

    await asyncio.sleep(0.01)
    async with sessions() as session:
        await job_service.retry_job(session, job.id)
    transitions.append(("retry_job", await _watermark(sessions)))

    await asyncio.sleep(0.01)
    async with sessions() as session:
        await job_service.mark_completed(session, job.id, {"ok": True})
    transitions.append(("mark_completed", await _watermark(sessions)))

    marks = [mark for _, mark in transitions]
    assert marks == sorted(marks), f"watermark did not advance monotonically: {transitions}"
    assert len(set(marks)) == len(marks), (
        f"a transition left updated_at untouched: {transitions}"
    )


async def test_status_counts_can_be_identical_while_the_list_changed(sessions):
    """Why the watermark exists instead of comparing the counts.

    One job leaves `processing` as another enters it: by_status is byte-identical,
    but two rows changed.
    """
    a = await _make(sessions)
    b = await _make(sessions)
    async with sessions() as session:
        await job_service.mark_processing(session, a.id)

    async def counts():
        async with sessions() as session:
            return await job_service.count_by(session, Job.status)

    before_counts = await counts()
    before_mark = await _watermark(sessions)
    await asyncio.sleep(0.01)

    # a: processing -> pending (a retry), b: pending -> processing.
    async with sessions() as session:
        await job_service.mark_pending_for_retry(session, a.id, {"message": "x"})
        await job_service.mark_processing(session, b.id)

    assert await counts() == before_counts, "test premise broken: counts differed"
    assert await _watermark(sessions) > before_mark, (
        "counts were identical and the watermark did not move — no change would "
        "be detected and the UI would show stale rows"
    )


async def test_deletion_is_caught_by_the_row_count_not_the_watermark(sessions):
    """Purging the newest-updated row can leave max(updated_at) lower, so the
    client pairs the watermark with `total`."""
    job = await _make(sessions)
    async with sessions() as session:
        await job_service.mark_failed(session, job.id, {"message": "boom"})
        await job_service.bulk_set_archived(session, archived=True, ids=[job.id])

    async with sessions() as session:
        counts_before = sum((await job_service.count_by(session, Job.status)).values())
        deleted = await job_service.purge_archived(session, ids=[job.id])
        counts_after = sum((await job_service.count_by(session, Job.status)).values())

    assert deleted == 1
    assert counts_after == counts_before - 1, "the row count must reveal a deletion"
