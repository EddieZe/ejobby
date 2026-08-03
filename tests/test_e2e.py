"""End-to-end: HTTP in, real worker, real queue, real database.

Every other test file exercises one layer. These run the whole path — submit over
HTTP, a worker claims from Redis, the handler runs, the result comes back through
`GET /jobs/{id}` — with runners and the scheduler running in-process against the
test database.

This is the coverage that was missing, and it is the coverage that matters most:
the two bugs that reached the running system during development (a worker that
crashed on every claim, and a reconciler that re-queued a job the claim guard then
refused forever) both broke exactly this path while every unit test stayed green.
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from backend import scheduler, worker
from backend.config import settings

FAST = 0.02  # handler sleep; long enough to be observable, short enough to be quick


@pytest_asyncio.fixture
async def fleet(sessions, queue, monkeypatch):
    """Two runners plus the scheduler, in-process, tuned for test timescales."""
    monkeypatch.setattr(settings, "queue_poll_interval", 0.02)
    monkeypatch.setattr(settings, "scheduler_tick_interval", 0.05)
    monkeypatch.setattr(settings, "reconcile_interval", 0.5)
    monkeypatch.setattr(settings, "lease_timeout", 2)
    monkeypatch.setattr(settings, "retry_base_delay", 0.1)
    monkeypatch.setattr(settings, "retry_factor", 1)
    monkeypatch.setattr(settings, "progress_update_interval", 0.0)

    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(worker.runner_loop(queue, stop, f"runner-{i}", sessions))
        for i in range(2)
    ]
    tasks.append(asyncio.create_task(scheduler.run_scheduler(queue, stop, sessions)))

    yield stop

    stop.set()
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=15)


async def until(check, *, timeout=15.0, interval=0.05):
    """Poll `check` until it returns a truthy value, or fail with what it last saw."""
    deadline = asyncio.get_event_loop().time() + timeout
    last = None
    while asyncio.get_event_loop().time() < deadline:
        last = await check()
        if last:
            return last
        await asyncio.sleep(interval)
    pytest.fail(f"condition never held within {timeout}s; last saw {last!r}")


async def wait_for_status(client, auth, job_id, *statuses, timeout=15.0):
    async def check():
        body = (await client.get(f"/jobs/{job_id}", headers=auth)).json()
        return body if body["status"] in statuses else None

    return await until(check, timeout=timeout)


# -- the headline flow ---------------------------------------------------------


async def test_submit_over_http_runs_and_returns_a_result(
    client, auth, fleet, handler
):
    """submit -> queue -> process -> complete, the assignment's first requirement."""
    async def echo(payload, ctx):
        await asyncio.sleep(FAST)
        return {"echoed": payload["value"]}

    job_type = handler(echo)
    created = await client.post(
        "/jobs", json={"type": job_type, "payload": {"value": 99}}, headers=auth
    )
    assert created.status_code == 201
    job_id = created.json()["id"]

    done = await wait_for_status(client, auth, job_id, "completed")

    assert done["result"] == {"echoed": 99}
    assert done["progress"] == 100
    assert done["attempts"] == 1
    assert done["started_at"] and done["completed_at"]


async def test_many_jobs_all_complete_exactly_once(client, auth, fleet, handler):
    runs: list[int] = []

    async def count(payload, ctx):
        await asyncio.sleep(FAST)
        runs.append(payload["n"])
        return {}

    job_type = handler(count)
    ids = []
    for n in range(25):
        created = await client.post(
            "/jobs", json={"type": job_type, "payload": {"n": n}}, headers=auth
        )
        ids.append(created.json()["id"])

    async def all_done():
        body = (await client.get("/jobs?status=completed&limit=100", headers=auth)).json()
        return body["total"] == 25 or None

    await until(all_done, timeout=25)

    assert sorted(runs) == list(range(25)), "a job ran twice or not at all"


# -- failure, retry, dead letter, recovery ------------------------------------


async def test_a_failing_job_retries_then_becomes_a_dead_letter(
    client, auth, fleet, handler
):
    attempts: list[int] = []

    async def always_fails(payload, ctx):
        attempts.append(ctx.attempt)
        raise RuntimeError("nope")

    created = await client.post(
        "/jobs",
        json={"type": handler(always_fails), "payload": {}, "max_attempts": 3},
        headers=auth,
    )
    job_id = created.json()["id"]

    failed = await wait_for_status(client, auth, job_id, "failed")

    assert failed["attempts"] == 3, "did not exhaust the retry schedule"
    assert attempts == [1, 2, 3], f"handler saw attempts {attempts}"
    assert failed["error"]["retryable"] is True

    # And it shows up as an untriaged dead letter.
    dlq = (
        await client.get("/jobs?status=failed&archived=false", headers=auth)
    ).json()
    assert job_id in [j["id"] for j in dlq["items"]]


async def test_a_non_retryable_failure_stops_after_one_attempt(
    client, auth, fleet, handler
):
    from backend.handlers.base import NonRetryableError

    calls: list[int] = []

    async def bad_input(payload, ctx):
        calls.append(1)
        raise NonRetryableError("cannot possibly work")

    created = await client.post(
        "/jobs",
        json={"type": handler(bad_input), "payload": {}, "max_attempts": 3},
        headers=auth,
    )

    failed = await wait_for_status(client, auth, created.json()["id"], "failed")

    assert failed["attempts"] == 1, "burned retries on an unfixable failure"
    assert len(calls) == 1
    assert failed["error"]["retryable"] is False


async def test_bulk_retry_from_the_api_puts_a_dead_letter_back_to_work(
    client, auth, fleet, handler
):
    """The triage loop end to end: fail, land in the DLQ, retry, succeed."""
    should_fail = {"value": True}

    async def flaky(payload, ctx):
        if should_fail["value"]:
            raise RuntimeError("still broken")
        return {"fixed": True}

    created = await client.post(
        "/jobs",
        json={"type": handler(flaky), "payload": {}, "max_attempts": 1},
        headers=auth,
    )
    job_id = created.json()["id"]
    await wait_for_status(client, auth, job_id, "failed")

    # The operator fixes the cause, then re-queues from the dead-letter view.
    should_fail["value"] = False
    bulk = await client.post(
        "/jobs/dead-letters/retry", json={"ids": [job_id]}, headers=auth
    )
    assert bulk.json()["affected"] == 1

    recovered = await wait_for_status(client, auth, job_id, "completed")
    assert recovered["result"] == {"fixed": True}
    assert recovered["attempts"] == 1, "a manual retry should start from a clean budget"


async def test_a_job_abandoned_mid_flight_is_reclaimed_and_finishes(
    sessions, queue, client, auth, monkeypatch, handler
):
    """Crash recovery over the whole path, with no worker left alive to finish it.

    A runner claims the job and is then killed outright. Nothing acks the lease, so
    only the scheduler's lease reclaim can rescue it — and a fresh runner has to
    pick it up and complete it.
    """
    monkeypatch.setattr(settings, "queue_poll_interval", 0.02)
    monkeypatch.setattr(settings, "scheduler_tick_interval", 0.05)
    monkeypatch.setattr(settings, "lease_timeout", 1)

    claimed = asyncio.Event()
    completions: list[str] = []

    async def slow_then_ok(payload, ctx):
        claimed.set()
        await asyncio.sleep(0.3)
        completions.append("done")
        return {"ok": True}

    created = await client.post(
        "/jobs", json={"type": handler(slow_then_ok), "payload": {}}, headers=auth
    )
    job_id = created.json()["id"]

    # First runner: claims, then is cancelled mid-handler — a hard crash.
    doomed_stop = asyncio.Event()
    doomed = asyncio.create_task(
        worker.runner_loop(queue, doomed_stop, "doomed", sessions)
    )
    await asyncio.wait_for(claimed.wait(), timeout=10)
    doomed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await doomed
    completions.clear()

    # Second fleet, started after the crash, must recover it via lease expiry.
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(worker.runner_loop(queue, stop, "rescuer", sessions)),
        asyncio.create_task(scheduler.run_scheduler(queue, stop, sessions)),
    ]
    try:
        done = await wait_for_status(client, auth, job_id, "completed", timeout=20)
    finally:
        stop.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=15)

    assert done["result"] == {"ok": True}
    assert completions == ["done"], "the rescued job did not actually re-run"
    # A crash is infrastructure failure, so it must not consume a retry.
    assert done["attempts"] == 1, f"the crash burned an attempt: {done['attempts']}"


# -- scheduling, cancellation, priority, progress -----------------------------


async def test_a_scheduled_job_waits_for_its_time_then_runs(
    client, auth, fleet, handler
):
    from datetime import datetime, timedelta, timezone

    ran = asyncio.Event()

    async def marker(payload, ctx):
        ran.set()
        return {}

    run_at = datetime.now(timezone.utc) + timedelta(seconds=1.5)
    created = await client.post(
        "/jobs",
        json={
            "type": handler(marker),
            "payload": {},
            "scheduled_at": run_at.isoformat(),
        },
        headers=auth,
    )
    job_id = created.json()["id"]
    assert created.json()["status"] == "scheduled"

    # Still waiting well before its time, with runners actively polling.
    await asyncio.sleep(0.5)
    assert not ran.is_set(), "a future-dated job ran early"
    assert (await client.get(f"/jobs/{job_id}", headers=auth)).json()[
        "status"
    ] == "scheduled"

    await wait_for_status(client, auth, job_id, "completed", timeout=20)
    assert ran.is_set()


async def test_cancelling_a_scheduled_job_stops_it_from_ever_running(
    client, auth, fleet, handler
):
    from datetime import datetime, timedelta, timezone

    ran: list[int] = []

    async def should_never_run(payload, ctx):
        ran.append(1)
        return {}

    run_at = datetime.now(timezone.utc) + timedelta(seconds=1)
    created = await client.post(
        "/jobs",
        json={
            "type": handler(should_never_run),
            "payload": {},
            "scheduled_at": run_at.isoformat(),
        },
        headers=auth,
    )
    job_id = created.json()["id"]

    assert (
        await client.post(f"/jobs/{job_id}/cancel", headers=auth)
    ).status_code == 200

    # Well past when it would have run, with the scheduler ticking throughout.
    await asyncio.sleep(1.5)
    assert ran == [], "a cancelled job executed anyway"
    assert (await client.get(f"/jobs/{job_id}", headers=auth)).json()[
        "status"
    ] == "cancelled"


async def test_priority_is_honoured_from_submission_through_execution(
    sessions, queue, client, auth, monkeypatch, handler
):
    """One runner, so execution order is deterministic and observable."""
    monkeypatch.setattr(settings, "queue_poll_interval", 0.02)

    order: list[int] = []
    done = asyncio.Event()

    async def record(payload, ctx):
        order.append(payload["p"])
        if len(order) == 5:
            done.set()
        return {}

    job_type = handler(record)
    # Submitted low-to-high, so insertion order is the reverse of correct.
    for priority in (1, 4, 2, 8, 6):
        await client.post(
            "/jobs",
            json={"type": job_type, "payload": {"p": priority}, "priority": priority},
            headers=auth,
        )

    stop = asyncio.Event()
    runner = asyncio.create_task(worker.runner_loop(queue, stop, "single", sessions))
    try:
        await asyncio.wait_for(done.wait(), timeout=20)
    finally:
        stop.set()
        await asyncio.wait_for(runner, timeout=10)

    assert order == [8, 6, 4, 2, 1], f"ran out of priority order: {order}"


async def test_progress_is_observable_through_the_api_while_running(
    client, auth, fleet
):
    created = await client.post(
        "/jobs",
        json={
            "type": "batch",
            "payload": {"items": list(range(8)), "item_delay_ms": 60},
        },
        headers=auth,
    )
    job_id = created.json()["id"]

    async def partway():
        body = (await client.get(f"/jobs/{job_id}", headers=auth)).json()
        return body if 0 < body["progress"] < 100 else None

    mid = await until(partway, timeout=15)
    assert mid["status"] == "processing"

    done = await wait_for_status(client, auth, job_id, "completed")
    assert done["progress"] == 100
    assert done["result"]["total"] == 8


async def test_an_idempotent_resubmission_executes_only_once(
    client, auth, fleet, handler
):
    runs: list[int] = []

    async def once(payload, ctx):
        runs.append(1)
        return {}

    job_type = handler(once)
    body = {"type": job_type, "payload": {}, "idempotency_key": "e2e-once"}

    first = await client.post("/jobs", json=body, headers=auth)
    second = await client.post("/jobs", json=body, headers=auth)

    assert first.status_code == 201
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"]

    await wait_for_status(client, auth, first.json()["id"], "completed")
    await asyncio.sleep(0.3)  # give a phantom second execution time to appear

    assert runs == [1], f"the job executed {len(runs)} times"
