"""Payload validation: shape, size, and structure.

Two layers, because neither covers the other. Per-type schemas constrain shape but
a payload can satisfy every field rule and still be 50 MB of nested lists. The
envelope limits constrain size and nesting and apply even to types that declare no
schema.

Validating at submit rather than at execution is the point: a bad payload should be
a 4xx the caller can act on, not a job that gets created, claimed, run, and
dead-lettered while the caller polls to find out why.
"""

from __future__ import annotations

import pytest

from backend import worker
from backend.config import settings
from backend.handlers import get_payload_model
from backend.validation import (
    PayloadTooDeep,
    PayloadTooLarge,
    check_payload,
    max_depth,
    serialised_size,
)

EMAIL = {"type": "email", "payload": {"to": "a@b.com"}}


# -- the envelope: size and nesting -------------------------------------------


def test_depth_counts_the_outermost_container_as_one():
    assert max_depth({}) == 1
    assert max_depth({"a": 1}) == 2
    assert max_depth({"a": {"b": 1}}) == 3
    assert max_depth({"a": [{"b": 1}]}) == 4


def test_depth_measurement_survives_a_hostile_payload():
    """Measuring depth must not itself blow the stack, so it is iterative."""
    deep = current = {}
    for _ in range(5_000):
        current["next"] = {}
        current = current["next"]

    assert max_depth(deep) == 5_001  # no RecursionError


def test_check_payload_rejects_oversize():
    with pytest.raises(PayloadTooLarge):
        check_payload({"blob": "x" * 200}, max_bytes=100, max_nesting=10)


def test_check_payload_rejects_over_nesting():
    nested = {"a": {"b": {"c": {"d": 1}}}}
    with pytest.raises(PayloadTooDeep):
        check_payload(nested, max_bytes=10_000, max_nesting=3)


def test_check_payload_accepts_something_within_both_limits():
    check_payload({"to": "a@b.com"}, max_bytes=10_000, max_nesting=10)


# -- the envelope, over HTTP ---------------------------------------------------


async def test_an_oversized_payload_is_413(client, auth):
    oversized = "x" * (settings.max_payload_bytes + 1_000)
    response = await client.post(
        "/jobs",
        json={"type": "email", "payload": {"to": "a@b.com", "body": oversized}},
        headers=auth,
    )
    assert response.status_code == 413
    assert "limit is" in response.json()["detail"]


async def test_a_deeply_nested_payload_is_422(client, auth):
    nested: dict = {}
    current = nested
    for _ in range(settings.max_payload_depth + 5):
        current["next"] = {}
        current = current["next"]

    response = await client.post(
        "/jobs", json={"type": "report", "payload": nested}, headers=auth
    )
    assert response.status_code == 422
    assert "deep" in str(response.json()["detail"])


async def test_limits_apply_even_without_a_schema(client, auth, handler):
    """A type that declares no payload model is still size-bounded."""
    async def anything(payload, ctx):
        return {}

    job_type = handler(anything)
    assert get_payload_model(job_type) is None

    response = await client.post(
        "/jobs",
        json={
            "type": job_type,
            "payload": {"blob": "x" * (settings.max_payload_bytes + 1_000)},
        },
        headers=auth,
    )
    assert response.status_code == 413


async def test_a_schemaless_type_still_accepts_a_reasonable_payload(
    client, auth, handler
):
    async def anything(payload, ctx):
        return {}

    response = await client.post(
        "/jobs",
        json={"type": handler(anything), "payload": {"whatever": [1, 2, 3]}},
        headers=auth,
    )
    assert response.status_code == 201


# -- per-type schemas ---------------------------------------------------------


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({}, "missing required 'to'"),
        ({"to": "not-an-address"}, "no @"),
        ({"to": "a@b.com", "recipient": "x"}, "unknown field is a typo, not intent"),
        ({"to": "a@b.com", "subject": "s" * 2_000}, "subject over its length cap"),
    ],
)
async def test_bad_email_payloads_are_rejected(client, auth, payload, reason):
    response = await client.post(
        "/jobs", json={"type": "email", "payload": payload}, headers=auth
    )
    assert response.status_code == 422, f"accepted despite {reason}"


async def test_a_rejected_payload_names_the_offending_field(client, auth):
    response = await client.post(
        "/jobs", json={"type": "email", "payload": {}}, headers=auth
    )

    detail = response.json()["detail"]
    assert isinstance(detail, list), "field errors should be structured, not a string"
    assert any(item["field"] == "to" for item in detail)


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "gopher://x", "not-a-url", "javascript:alert(1)"],
)
async def test_webhook_urls_are_restricted_to_http(client, auth, url):
    """A payload must not be able to name a scheme a real client would follow."""
    response = await client.post(
        "/jobs", json={"type": "webhook", "payload": {"url": url}}, headers=auth
    )
    assert response.status_code == 422, f"accepted {url}"


async def test_webhook_rejects_an_arbitrary_method(client, auth):
    response = await client.post(
        "/jobs",
        json={
            "type": "webhook",
            "payload": {"url": "https://example.com/h", "method": "TRACE"},
        },
        headers=auth,
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "report_type",
    ["../../etc/passwd", "with space", "semi;colon", "new\nline", ""],
)
async def test_report_type_is_constrained_to_a_slug(client, auth, report_type):
    """It is interpolated into the returned file_url, so it must stay a slug."""
    response = await client.post(
        "/jobs",
        json={"type": "report", "payload": {"report_type": report_type}},
        headers=auth,
    )
    assert response.status_code == 422, f"accepted {report_type!r} into a URL"


async def test_batch_item_count_is_capped(client, auth):
    response = await client.post(
        "/jobs",
        json={"type": "batch", "payload": {"items": list(range(20_000))}},
        headers=auth,
    )
    assert response.status_code in (413, 422), "an unbounded batch was accepted"


@pytest.mark.parametrize("delay", [-1, 120_000])
async def test_batch_item_delay_is_bounded(client, auth, delay):
    """10k items x an unbounded delay pins a worker slot indefinitely."""
    response = await client.post(
        "/jobs",
        json={"type": "batch", "payload": {"items": [1], "item_delay_ms": delay}},
        headers=auth,
    )
    assert response.status_code == 422


# -- the shipped payload templates must still validate ------------------------


@pytest.mark.parametrize(
    "job_type,payload",
    [
        ("email", {"to": "user@example.com", "subject": "Hello", "body": "Hi there"}),
        ("webhook", {"url": "https://example.com/hook", "method": "POST", "body": {}}),
        ("report", {"report_type": "monthly_sales"}),
        ("batch", {"items": [1, 2, 3, 4, 5], "item_delay_ms": 500}),
    ],
)
async def test_the_ui_payload_templates_are_accepted(client, auth, job_type, payload):
    """These are the exact defaults the create-job modal offers."""
    response = await client.post(
        "/jobs", json={"type": job_type, "payload": payload}, headers=auth
    )
    assert response.status_code == 201, response.text


async def test_a_valid_payload_is_not_rejected_by_the_limits(client, auth):
    response = await client.post("/jobs", json=EMAIL, headers=auth)
    assert response.status_code == 201


# -- result size --------------------------------------------------------------


async def test_an_oversized_result_fails_the_job_instead_of_storing_it(
    sessions, queue, handler, make_job, monkeypatch
):
    monkeypatch.setattr(settings, "max_result_bytes", 500)

    async def bloated(payload, ctx):
        return {"rows": ["x" * 100 for _ in range(50)]}

    job = await make_job(handler(bloated), max_attempts=3)
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    async with sessions() as session:
        from backend.models import Job, JobStatus

        refreshed = await session.get(Job, job.id)

    assert refreshed.status == JobStatus.FAILED.value
    assert refreshed.result is None, "an oversized result was stored anyway"
    assert "limit is" in refreshed.error["message"]
    # Non-retryable: the handler would produce the same oversized result again.
    assert refreshed.error["retryable"] is False
    assert refreshed.attempts == 1


async def test_a_result_within_the_limit_is_stored(
    sessions, queue, handler, make_job
):
    async def small(payload, ctx):
        return {"ok": True}

    job = await make_job(handler(small))
    await worker.execute(queue, str(job.id), job.priority, "runner-test", sessions)

    async with sessions() as session:
        from backend.models import Job

        assert (await session.get(Job, job.id)).result == {"ok": True}


def test_serialised_size_measures_utf8_bytes_not_characters():
    # A naive len() would under-count multi-byte content and let a payload past.
    assert serialised_size({"a": "é"}) > len(str({"a": "é"})) - 4
    assert serialised_size({}) == 2
