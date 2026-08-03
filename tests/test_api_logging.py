"""Every API-side state transition must emit a job-tagged event.

The request middleware records *that* a call happened; these records say *what it
changed*. Without them a `job_id` search returns only the worker's half of the
story — a job would appear to have been created by nobody and cancelled by no
one.

Field names deliberately match the worker's (`job_id`, `job_type`, `priority`) so
one query spans both sides.
"""

from __future__ import annotations

import io
import json
import logging
import uuid

import pytest
import pytest_asyncio

from backend.logging_config import JsonFormatter
from backend.models import LogLevel
from backend.services import jobs as job_service

EMAIL = {"type": "email", "payload": {"to": "a@b.com"}}


@pytest_asyncio.fixture
async def events():
    """Capture what the API's job logger emits, as parsed JSON."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())

    api_logger = logging.getLogger("ejobby.api.jobs")
    api_logger.addHandler(handler)
    previous_level = api_logger.level
    api_logger.setLevel(logging.INFO)

    def parsed() -> list[dict]:
        return [json.loads(line) for line in stream.getvalue().splitlines() if line]

    yield parsed

    api_logger.removeHandler(handler)
    api_logger.setLevel(previous_level)


def _find(entries: list[dict], message: str) -> dict:
    matches = [e for e in entries if e["msg"] == message]
    assert matches, f"no {message!r} event in {[e['msg'] for e in entries]}"
    return matches[-1]


# -- create --------------------------------------------------------------------


async def test_creating_a_job_emits_a_job_tagged_event(client, auth, events):
    created = await client.post("/jobs", json={**EMAIL, "priority": 7}, headers=auth)
    job_id = created.json()["id"]

    event = _find(events(), "job created")

    assert event["job_id"] == job_id
    assert event["job_type"] == "email"
    assert event["priority"] == 7
    assert event["job_status"] == "pending"
    assert event["level"] == "INFO"


async def test_a_deduplicated_submission_is_distinguishable_from_a_create(
    client, auth, events
):
    body = {**EMAIL, "idempotency_key": f"key-{uuid.uuid4().hex}"}
    await client.post("/jobs", json=body, headers=auth)
    await client.post("/jobs", json=body, headers=auth)

    entries = events()
    messages = [e["msg"] for e in entries]

    assert messages.count("job created") == 1, "a duplicate logged as a fresh create"
    dedup = _find(entries, "job submission deduplicated")
    assert dedup["idempotency_key"] == body["idempotency_key"]


async def test_a_scheduled_job_records_when_it_will_run(client, auth, events):
    await client.post(
        "/jobs", json={**EMAIL, "scheduled_at": "2999-01-01T00:00:00Z"}, headers=auth
    )

    event = _find(events(), "job created")

    assert event["job_status"] == "scheduled"
    assert event["scheduled_at"].startswith("2999-01-01")


async def test_a_rejected_submission_logs_no_transition(client, auth, events):
    await client.post("/jobs", json={"type": "_nope", "payload": {}}, headers=auth)

    assert events() == [], "a 400 is not a state change and should not log one"


# -- cancel --------------------------------------------------------------------


async def test_cancelling_emits_an_event_with_the_previous_status(
    client, auth, events
):
    created = await client.post("/jobs", json=EMAIL, headers=auth)
    job_id = created.json()["id"]

    await client.post(f"/jobs/{job_id}/cancel", headers=auth)

    event = _find(events(), "job cancelled")
    assert event["job_id"] == job_id
    assert event["previous_status"] == "pending"


async def test_a_refused_cancel_is_logged_with_the_blocking_status(
    client, auth, events, sessions, make_job
):
    """"Why didn't my cancel work" is answerable from the log, not just the 409."""
    job = await make_job("email")
    async with sessions() as session:
        await job_service.mark_processing(session, job.id)

    response = await client.post(f"/jobs/{job.id}/cancel", headers=auth)
    assert response.status_code == 409

    event = _find(events(), "job cancel refused")
    assert event["job_id"] == str(job.id)
    assert event["job_status"] == "processing"


# -- retry ---------------------------------------------------------------------


async def test_retrying_emits_an_event(client, auth, events, sessions, make_job):
    job = await make_job("email")
    async with sessions() as session:
        await job_service.mark_processing(session, job.id)
        await job_service.mark_failed(session, job.id, {"message": "boom"})

    await client.post(f"/jobs/{job.id}/retry", headers=auth)

    event = _find(events(), "job retried")
    assert event["job_id"] == str(job.id)
    assert event["previous_attempts"] == 1


async def test_a_refused_retry_is_logged(client, auth, events):
    created = await client.post("/jobs", json=EMAIL, headers=auth)

    await client.post(f"/jobs/{created.json()['id']}/retry", headers=auth)

    event = _find(events(), "job retry refused")
    assert event["job_status"] == "pending"


# -- bulk dead-letter actions --------------------------------------------------


async def _failed_job(sessions, make_job):
    job = await make_job("email")
    async with sessions() as session:
        await job_service.mark_failed(session, job.id, {"message": "boom"})
    return job


async def test_bulk_archive_records_scope_and_outcome(
    client, auth, events, sessions, make_job
):
    job = await _failed_job(sessions, make_job)

    await client.post(
        "/jobs/dead-letters/archive", json={"ids": [str(job.id)]}, headers=auth
    )

    event = _find(events(), "dead letters archived")
    assert event["affected"] == 1
    assert event["selection"] == "ids"
    assert event["selected_ids"] == 1


async def test_a_filter_based_bulk_call_records_the_filter_not_ids(
    client, auth, events, sessions, make_job
):
    await _failed_job(sessions, make_job)

    await client.post(
        "/jobs/dead-letters/archive", json={"type": "email"}, headers=auth
    )

    event = _find(events(), "dead letters archived")
    assert event["selection"] == "filter"
    assert event["filter_type"] == "email"
    assert event["selected_ids"] is None


async def test_purge_is_logged_at_warning_as_an_audit_record(
    client, auth, events, sessions, make_job
):
    """The only irreversible operation in the API, so it must not blend into INFO."""
    job = await _failed_job(sessions, make_job)
    async with sessions() as session:
        await job_service.bulk_set_archived(session, archived=True, ids=[job.id])

    await client.post(
        "/jobs/dead-letters/purge", json={"ids": [str(job.id)]}, headers=auth
    )

    event = _find(events(), "dead letters purged")
    assert event["level"] == "WARNING", "a destructive action logged as routine INFO"
    assert event["affected"] == 1


# -- the point of the exercise -------------------------------------------------


async def test_one_job_id_query_returns_the_whole_api_side_history(
    client, auth, events
):
    created = await client.post("/jobs", json=EMAIL, headers=auth)
    job_id = created.json()["id"]
    await client.post(f"/jobs/{job_id}/cancel", headers=auth)

    mine = [e for e in events() if e.get("job_id") == job_id]

    assert [e["msg"] for e in mine] == ["job created", "job cancelled"]
    # Same field names the worker uses, so its lines join onto these.
    assert all(e["job_type"] == "email" for e in mine)


async def test_context_does_not_leak_between_requests(client, auth, events):
    first = await client.post("/jobs", json=EMAIL, headers=auth)
    second = await client.post("/jobs", json=EMAIL, headers=auth)

    creates = [e for e in events() if e["msg"] == "job created"]

    assert len(creates) == 2
    assert creates[0]["job_id"] == first.json()["id"]
    assert creates[1]["job_id"] == second.json()["id"]
    assert creates[0]["job_id"] != creates[1]["job_id"]
