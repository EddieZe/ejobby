"""Worker liveness reporting on /health.

Queue depth alone cannot tell "a backlog being worked through" from "a backlog
with nobody to work it", and those need opposite responses. These tests cover the
registry that closes that gap, and the staleness window that lets a dead worker
age out without anything cleaning up after it.
"""

from __future__ import annotations

import asyncio
import uuid

from backend import worker
from backend.queue import WORKERS_INFO_KEY, WORKERS_KEY


def _info(active: int = 0, concurrency: int = 4) -> dict:
    return {
        "pid": 123,
        "hostname": "host-a",
        "concurrency": concurrency,
        "active": active,
        "started_at": "2026-08-03T00:00:00+00:00",
    }


# -- the registry --------------------------------------------------------------


async def test_a_heartbeat_registers_the_worker(queue):
    await queue.heartbeat_worker("host-a:1", _info(active=2))

    alive = await queue.alive_workers(stale_after_s=60)

    assert len(alive) == 1
    assert alive[0]["id"] == "host-a:1"
    assert alive[0]["active"] == 2
    assert alive[0]["concurrency"] == 4
    assert alive[0]["last_seen_age_s"] < 5


async def test_repeated_heartbeats_update_rather_than_duplicate(queue):
    await queue.heartbeat_worker("host-a:1", _info(active=0))
    await queue.heartbeat_worker("host-a:1", _info(active=3))

    alive = await queue.alive_workers(stale_after_s=60)

    assert len(alive) == 1, "the same worker was registered twice"
    assert alive[0]["active"] == 3, "later heartbeat did not win"


async def test_several_workers_are_reported_separately(queue):
    await queue.heartbeat_worker("host-a:1", _info(active=1))
    await queue.heartbeat_worker("host-b:1", _info(active=4))

    alive = await queue.alive_workers(stale_after_s=60)

    assert {w["id"] for w in alive} == {"host-a:1", "host-b:1"}
    assert sum(w["active"] for w in alive) == 5


async def test_a_worker_that_stops_reporting_ages_out(queue):
    await queue.heartbeat_worker("host-a:1", _info())
    await asyncio.sleep(0.05)

    # A staleness window shorter than the age makes it stale by definition.
    assert await queue.alive_workers(stale_after_s=0.01) == []


async def test_stale_workers_are_pruned_not_merely_hidden(queue):
    await queue.heartbeat_worker("host-a:1", _info())
    await asyncio.sleep(0.05)

    await queue.alive_workers(stale_after_s=0.01)

    # Otherwise the registry grows forever with every worker ever started.
    assert await queue.redis.zcard(WORKERS_KEY) == 0
    assert await queue.redis.hlen(WORKERS_INFO_KEY) == 0


async def test_a_clean_shutdown_deregisters_immediately(queue):
    await queue.heartbeat_worker("host-a:1", _info())

    await queue.deregister_worker("host-a:1")

    assert await queue.alive_workers(stale_after_s=60) == [], (
        "a gracefully stopped worker should be gone at once, not stale for 15s"
    )


# -- what /health reports ------------------------------------------------------


async def test_health_reports_no_workers_when_none_are_running(client):
    body = (await client.get("/health")).json()

    assert body["workers"]["count"] == 0
    assert body["workers"]["capacity"] == 0
    assert body["workers"]["instances"] == []


async def test_health_aggregates_capacity_and_active_across_workers(client, queue):
    await queue.heartbeat_worker("host-a:1", _info(active=2, concurrency=4))
    await queue.heartbeat_worker("host-b:1", _info(active=1, concurrency=8))

    workers = (await client.get("/health")).json()["workers"]

    assert workers["count"] == 2
    assert workers["capacity"] == 12
    assert workers["active"] == 3
    assert {w["id"] for w in workers["instances"]} == {"host-a:1", "host-b:1"}


async def test_stalled_is_true_only_when_work_is_waiting_with_no_workers(client, queue):
    # Queued work, nobody to run it: the diagnosis depth alone cannot make.
    await queue.enqueue_ready(str(uuid.uuid4()), 0)
    stalled = (await client.get("/health")).json()

    assert stalled["queue"]["pending"] == 1
    assert stalled["workers"]["stalled"] is True

    # Same backlog, but a worker is alive — a healthy queue, not a stall.
    await queue.heartbeat_worker("host-a:1", _info())
    healthy = (await client.get("/health")).json()

    assert healthy["queue"]["pending"] == 1
    assert healthy["workers"]["stalled"] is False


async def test_an_idle_system_is_not_reported_as_stalled(client):
    body = (await client.get("/health")).json()

    assert body["queue"]["pending"] == 0
    assert body["workers"]["count"] == 0
    assert body["workers"]["stalled"] is False, "no work and no workers is idle, not stalled"


async def test_worker_fleet_health_does_not_flip_the_liveness_status(client, queue):
    """A load balancer probes this endpoint; a dead fleet must not take the API
    out of rotation as well."""
    await queue.enqueue_ready(str(uuid.uuid4()), 0)

    body = (await client.get("/health")).json()

    assert body["workers"]["stalled"] is True
    assert body["status"] == "ok", "API liveness should not depend on the workers"


# -- the in-flight counter the heartbeat publishes -----------------------------


async def test_active_count_tracks_a_running_job(sessions, queue, handler, make_job):
    observed: list[int] = []

    async def peek(payload, ctx):
        observed.append(worker.active_jobs())
        return {}

    job = await make_job(handler(peek))
    assert worker.active_jobs() == 0

    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    assert observed == [1], "a running job was not counted as active"
    assert worker.active_jobs() == 0, "the counter leaked after the job finished"


async def test_active_count_is_released_when_a_job_fails(
    sessions, queue, handler, make_job
):
    async def boom(payload, ctx):
        raise RuntimeError("nope")

    job = await make_job(handler(boom), max_attempts=1)
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    assert worker.active_jobs() == 0, "a failed job left the slot counted as busy"
