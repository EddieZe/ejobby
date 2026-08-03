"""HTTP-level tests: the API as a client actually sees it.

Everything else in this suite calls the service layer directly, which skips the
whole request path — routing, auth, Pydantic validation, status codes, and the
enqueue that happens after the row is committed. These drive the real ASGI app.

The app's dependencies are overridden onto the test database and test Redis, so
these never touch dev data and no server needs to be running.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from backend.api.deps import get_queue
from backend.config import settings
from backend.db import get_session
from backend.main import app
from backend.models import Job, JobStatus
from backend.services import jobs as job_service


@pytest_asyncio.fixture
async def client(sessions, queue):
    async def _override_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[get_queue] = lambda: queue
    # ASGITransport does not run the lifespan, so app.state.queue is never set —
    # which is fine precisely because get_queue is overridden.
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def auth(client):
    """Headers carrying a real token from the real endpoint."""
    response = await client.post(
        "/auth/token",
        json={"username": settings.demo_user, "password": settings.demo_password},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


EMAIL = {"type": "email", "payload": {"to": "a@b.com"}}


# -- auth ----------------------------------------------------------------------


async def test_valid_credentials_return_a_bearer_token(client):
    response = await client.post(
        "/auth/token",
        json={"username": settings.demo_user, "password": settings.demo_password},
    )
    body = response.json()
    assert response.status_code == 200
    assert body["token_type"] == "bearer"
    assert body["access_token"]
    assert body["expires_in"] == settings.jwt_expires_in


async def test_wrong_credentials_are_rejected(client):
    response = await client.post(
        "/auth/token", json={"username": "demo", "password": "wrong"}
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/jobs"),
        ("post", "/jobs"),
        ("get", "/stats"),
        ("get", f"/jobs/{uuid.uuid4()}"),
    ],
)
async def test_endpoints_require_a_token(client, method, path):
    response = await getattr(client, method)(path)
    assert response.status_code == 401, f"{method.upper()} {path} was not protected"


async def test_a_malformed_token_is_rejected(client):
    response = await client.get("/jobs", headers={"Authorization": "Bearer nonsense"})
    assert response.status_code == 401


# -- submission and retrieval --------------------------------------------------


async def test_submit_then_retrieve_a_job(client, auth, queue):
    created = await client.post("/jobs", json={**EMAIL, "priority": 5}, headers=auth)
    assert created.status_code == 201, created.text
    job = created.json()
    assert job["status"] == JobStatus.PENDING.value
    assert job["priority"] == 5
    assert job["attempts"] == 0
    assert job["result"] is None

    # Submission must also have queued it — the row alone is not enough.
    assert (await queue.stats())["ready"] == 1, "job was created but never enqueued"

    fetched = await client.get(f"/jobs/{job['id']}", headers=auth)
    assert fetched.status_code == 200
    assert fetched.json()["id"] == job["id"]
    assert fetched.json()["payload"] == EMAIL["payload"]


async def test_retrieving_an_unknown_job_is_a_404(client, auth):
    response = await client.get(f"/jobs/{uuid.uuid4()}", headers=auth)
    assert response.status_code == 404


async def test_an_unknown_job_type_is_rejected(client, auth):
    response = await client.post(
        "/jobs", json={"type": "_no_such_type", "payload": {}}, headers=auth
    )
    assert response.status_code == 400
    assert "_no_such_type" in response.json()["detail"]


@pytest.mark.parametrize("priority", [101, -101])
async def test_out_of_range_priority_is_a_validation_error(client, auth, priority):
    response = await client.post(
        "/jobs", json={**EMAIL, "priority": priority}, headers=auth
    )
    assert response.status_code == 422


async def test_a_future_scheduled_job_is_created_scheduled(client, auth, queue):
    response = await client.post(
        "/jobs", json={**EMAIL, "scheduled_at": "2999-01-01T00:00:00Z"}, headers=auth
    )
    assert response.status_code == 201
    assert response.json()["status"] == JobStatus.SCHEDULED.value

    stats = await queue.stats()
    assert stats["scheduled"] == 1
    assert stats["ready"] == 0, "a future job must not be immediately runnable"


# -- listing and filtering -----------------------------------------------------


async def test_list_filters_by_status_and_type(client, auth, sessions, make_job):
    email = await make_job("email")
    report = await make_job("report")
    async with sessions() as session:
        await job_service.mark_failed(session, report.id, {"message": "boom"})

    by_type = await client.get("/jobs?type=report", headers=auth)
    assert [j["id"] for j in by_type.json()["items"]] == [str(report.id)]

    by_status = await client.get("/jobs?status=pending", headers=auth)
    assert [j["id"] for j in by_status.json()["items"]] == [str(email.id)]

    both = await client.get("/jobs?status=failed&type=email", headers=auth)
    assert both.json()["items"] == [], "filters should combine, not widen"


async def test_list_reports_total_and_honours_limit(client, auth, make_job):
    for _ in range(5):
        await make_job("email")

    response = await client.get("/jobs?limit=2", headers=auth)
    body = response.json()
    assert len(body["items"]) == 2
    assert body["total"] == 5, "total must count matches, not the page"
    assert body["limit"] == 2


async def test_offset_pages_do_not_overlap(client, auth, make_job):
    for _ in range(6):
        await make_job("email")

    first = await client.get("/jobs?limit=3&offset=0", headers=auth)
    second = await client.get("/jobs?limit=3&offset=3", headers=auth)

    ids_a = {j["id"] for j in first.json()["items"]}
    ids_b = {j["id"] for j in second.json()["items"]}
    assert len(ids_a) == len(ids_b) == 3
    assert ids_a.isdisjoint(ids_b)


# -- idempotency ---------------------------------------------------------------


async def test_reusing_an_idempotency_key_returns_the_original_job(
    client, auth, sessions
):
    body = {**EMAIL, "idempotency_key": f"key-{uuid.uuid4().hex}"}

    first = await client.post("/jobs", json=body, headers=auth)
    second = await client.post("/jobs", json=body, headers=auth)

    assert first.status_code == 201
    assert second.status_code == 200, "a duplicate submission should not be a create"
    assert second.json()["id"] == first.json()["id"]

    listed = await client.get("/jobs", headers=auth)
    assert listed.json()["total"] == 1, "a duplicate job row was created"


# -- cancel --------------------------------------------------------------------


async def test_cancel_a_pending_job_then_conflict_on_the_second_try(client, auth):
    created = await client.post("/jobs", json=EMAIL, headers=auth)
    job_id = created.json()["id"]

    cancelled = await client.post(f"/jobs/{job_id}/cancel", headers=auth)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == JobStatus.CANCELLED.value

    again = await client.post(f"/jobs/{job_id}/cancel", headers=auth)
    assert again.status_code == 409


async def test_cancelling_a_processing_job_is_a_conflict(client, auth, sessions, make_job):
    job = await make_job("email")
    async with sessions() as session:
        await job_service.mark_processing(session, job.id)

    response = await client.post(f"/jobs/{job.id}/cancel", headers=auth)
    assert response.status_code == 409


async def test_cancelling_an_unknown_job_is_a_404(client, auth):
    response = await client.post(f"/jobs/{uuid.uuid4()}/cancel", headers=auth)
    assert response.status_code == 404


# -- retry ---------------------------------------------------------------------


async def test_retrying_a_failed_job_requeues_it(client, auth, sessions, queue, make_job):
    job = await make_job("email")
    async with sessions() as session:
        await job_service.mark_processing(session, job.id)
        await job_service.mark_failed(session, job.id, {"message": "boom"})

    response = await client.post(f"/jobs/{job.id}/retry", headers=auth)
    body = response.json()

    assert response.status_code == 200
    assert body["status"] == JobStatus.PENDING.value
    assert body["attempts"] == 0, "a manual retry should reset the attempt budget"
    assert body["error"] is None
    assert (await queue.stats())["ready"] == 1, "retry did not re-enqueue"


async def test_retrying_a_job_that_is_not_failed_is_a_conflict(client, auth):
    created = await client.post("/jobs", json=EMAIL, headers=auth)
    response = await client.post(f"/jobs/{created.json()['id']}/retry", headers=auth)
    assert response.status_code == 409


# -- logs, health, stats -------------------------------------------------------


async def test_job_logs_are_returned_in_order(client, auth, sessions, make_job):
    from backend.models import LogLevel

    job = await make_job("email")
    async with sessions() as session:
        await job_service.add_log(session, job.id, LogLevel.INFO, "first")
        await job_service.add_log(session, job.id, LogLevel.ERROR, "second", {"n": 1})

    response = await client.get(f"/jobs/{job.id}/logs", headers=auth)
    items = response.json()["items"]

    assert response.status_code == 200
    assert [(i["level"], i["message"]) for i in items] == [
        ("info", "first"),
        ("error", "second"),
    ]
    assert items[1]["meta"] == {"n": 1}


async def test_health_needs_no_token_and_reports_queue_depth(client, queue):
    await queue.enqueue_ready(str(uuid.uuid4()), 0)

    response = await client.get("/health")
    body = response.json()

    assert response.status_code == 200
    assert body["status"] == "ok"
    assert body["db"] == "ok" and body["redis"] == "ok"
    assert body["queue"]["pending"] == 1


async def test_stats_returns_zero_filled_buckets_and_a_watermark(client, auth, make_job):
    await make_job("email")

    body = (await client.get("/stats", headers=auth)).json()

    assert body["total"] == 1
    # Every status present even at zero, so charts never see a missing key.
    assert set(body["by_status"]) == {s.value for s in JobStatus}
    assert body["by_status"]["pending"] == 1
    assert body["by_status"]["completed"] == 0
    assert set(body["by_type"]) == {"email", "webhook", "report", "batch"}
    assert body["watermark"] is not None
    assert body["dead_letters"] == {"total": 0, "unarchived": 0}


# -- dead-letter bulk routes ---------------------------------------------------


async def test_bulk_routes_cannot_reach_a_live_job(client, auth, sessions, make_job):
    """The literal /dead-letters/* paths must not be swallowed by /{job_id}, and
    must refuse anything that is not a failed job."""
    pending = await make_job("email")

    retried = await client.post(
        "/jobs/dead-letters/retry", json={"ids": [str(pending.id)]}, headers=auth
    )
    purged = await client.post(
        "/jobs/dead-letters/purge", json={"ids": [str(pending.id)]}, headers=auth
    )

    assert retried.json() == {"affected": 0, "capped": False}
    assert purged.json() == {"affected": 0, "capped": False}

    async with sessions() as session:
        assert (await session.get(Job, pending.id)).status == JobStatus.PENDING.value
