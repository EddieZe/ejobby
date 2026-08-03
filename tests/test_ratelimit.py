"""Submission rate limiting: 100 jobs/minute and 1000/hour per user.

Two things here are easy to get wrong and are tested directly: that concurrent
requests cannot all slip past a single under-limit reading, and that the window
actually slides rather than resetting on a clock boundary.

Window behaviour is tested against `RateLimiter` with an injected clock, because
proving a sliding window with real sleeps would mean minute-long tests.
"""

from __future__ import annotations

import asyncio

import pytest

from backend.api.deps import get_rate_limiter
from backend.config import settings
from backend.main import app
from backend.ratelimit import RateLimiter

EMAIL = {"type": "email", "payload": {"to": "a@b.com"}}

MINUTE = 60_000
HOUR = 3_600_000


@pytest.fixture
def limiter(queue) -> RateLimiter:
    return RateLimiter(queue.redis)


# -- the window, with a controlled clock ---------------------------------------


async def test_requests_under_the_limit_are_allowed(limiter):
    for i in range(5):
        decision = await limiter.consume(
            "u", per_minute=10, per_hour=100, now_ms=1_000 + i
        )
        assert decision.allowed
        assert decision.minute_count == i + 1


async def test_the_minute_limit_stops_the_next_request(limiter):
    for i in range(3):
        await limiter.consume("u", per_minute=3, per_hour=100, now_ms=1_000 + i)

    denied = await limiter.consume("u", per_minute=3, per_hour=100, now_ms=1_010)

    assert denied.allowed is False
    assert denied.scope == "minute"
    assert denied.retry_after_s >= 1, "Retry-After of 0 invites an instant retry"


async def test_the_window_slides_rather_than_resetting(limiter):
    """The reason this is not a fixed window: no boundary a caller can exploit."""
    now = 10 * MINUTE
    for i in range(3):
        await limiter.consume("u", per_minute=3, per_hour=100, now_ms=now + i)

    assert not (
        await limiter.consume("u", per_minute=3, per_hour=100, now_ms=now + 100)
    ).allowed

    # Just past a full minute after the *oldest* request, one slot frees up —
    # not the whole allowance.
    freed = await limiter.consume(
        "u", per_minute=3, per_hour=100, now_ms=now + MINUTE + 1
    )
    assert freed.allowed
    assert freed.minute_count == 3, "the window released one slot, not all three"


async def test_the_hour_limit_bites_even_when_the_minute_limit_does_not(limiter):
    # Spread requests a minute apart so the per-minute window never fills.
    for i in range(5):
        decision = await limiter.consume(
            "u", per_minute=100, per_hour=5, now_ms=(i + 1) * MINUTE
        )
        assert decision.allowed

    denied = await limiter.consume("u", per_minute=100, per_hour=5, now_ms=6 * MINUTE)

    assert denied.allowed is False
    assert denied.scope == "hour"


async def test_entries_older_than_an_hour_stop_counting(limiter):
    newest = 1_000 + 4
    for i in range(5):
        await limiter.consume("u", per_minute=100, per_hour=5, now_ms=1_000 + i)

    # Past the hour mark of the *newest* entry, so every one of the five is
    # outside the window — not just the oldest few.
    later = await limiter.consume(
        "u", per_minute=100, per_hour=5, now_ms=newest + HOUR + 1
    )

    assert later.allowed
    assert later.hour_count == 1, "expired entries were not pruned"


async def test_only_entries_past_the_window_are_pruned(limiter):
    """The prune is a boundary, not a flush: entries still inside the hour keep
    counting even while older ones are dropped."""
    for i in range(5):
        await limiter.consume("u", per_minute=100, per_hour=50, now_ms=1_000 + i)

    # Cutoff lands between the entries, so the two oldest go and three remain.
    decision = await limiter.consume(
        "u", per_minute=100, per_hour=50, now_ms=1_001 + HOUR
    )

    assert decision.hour_count == 4, "expected 3 survivors plus this request"


async def test_a_rejected_request_does_not_consume_quota(limiter):
    for i in range(3):
        await limiter.consume("u", per_minute=3, per_hour=100, now_ms=1_000 + i)

    for _ in range(10):
        await limiter.consume("u", per_minute=3, per_hour=100, now_ms=1_010)

    # If rejections counted, the hour bucket would now hold 13 and the caller
    # would be locked out far longer than its actual usage warrants.
    state = await limiter.consume("u", per_minute=100, per_hour=100, now_ms=1_020)
    assert state.hour_count == 4, "rejected requests were charged to the caller"


async def test_budgets_are_per_user(limiter):
    for i in range(3):
        await limiter.consume("alice", per_minute=3, per_hour=100, now_ms=1_000 + i)

    assert not (
        await limiter.consume("alice", per_minute=3, per_hour=100, now_ms=1_010)
    ).allowed
    assert (
        await limiter.consume("bob", per_minute=3, per_hour=100, now_ms=1_010)
    ).allowed, "one user exhausted another user's budget"


async def test_concurrent_requests_cannot_all_pass_one_under_limit_reading(limiter):
    """The reason check-and-consume is a single Lua script.

    As separate round trips, 20 concurrent callers all read "0 used" and all
    proceed — the limit would then bound sequential traffic only, which is not
    the traffic it exists to bound.
    """
    results = await asyncio.gather(
        *[
            limiter.consume("u", per_minute=5, per_hour=100, now_ms=1_000)
            for _ in range(20)
        ]
    )

    allowed = [r for r in results if r.allowed]
    assert len(allowed) == 5, f"{len(allowed)} passed a limit of 5"


# -- over HTTP -----------------------------------------------------------------


async def test_submitting_past_the_limit_returns_429_with_retry_after(
    client, auth, monkeypatch
):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 3)

    for _ in range(3):
        assert (await client.post("/jobs", json=EMAIL, headers=auth)).status_code == 201

    blocked = await client.post("/jobs", json=EMAIL, headers=auth)

    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.headers["X-RateLimit-Limit"] == "3"
    assert blocked.headers["X-RateLimit-Scope"] == "minute"
    assert "per minute" in blocked.json()["detail"]


async def test_a_rate_limited_submission_creates_no_job(client, auth, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 2)
    for _ in range(2):
        await client.post("/jobs", json=EMAIL, headers=auth)
    await client.post("/jobs", json=EMAIL, headers=auth)  # rejected

    listed = await client.get("/jobs", headers=auth)

    assert listed.json()["total"] == 2, "a rejected submission still created a row"


async def test_reads_and_lifecycle_routes_are_not_rate_limited(
    client, auth, monkeypatch
):
    """Rejecting a cancel because someone submitted too much would be backwards."""
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)

    created = await client.post("/jobs", json=EMAIL, headers=auth)
    job_id = created.json()["id"]
    assert (await client.post("/jobs", json=EMAIL, headers=auth)).status_code == 429

    assert (await client.get("/jobs", headers=auth)).status_code == 200
    assert (await client.get(f"/jobs/{job_id}", headers=auth)).status_code == 200
    assert (await client.get("/stats", headers=auth)).status_code == 200
    assert (await client.post(f"/jobs/{job_id}/cancel", headers=auth)).status_code == 200


async def test_the_limit_can_be_turned_off(client, auth, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)

    for _ in range(4):
        response = await client.post("/jobs", json=EMAIL, headers=auth)
        assert response.status_code == 201


async def test_an_idempotent_duplicate_still_consumes_quota(
    client, auth, monkeypatch
):
    """Otherwise reusing one key is an unlimited free request."""
    monkeypatch.setattr(settings, "rate_limit_per_minute", 2)
    body = {**EMAIL, "idempotency_key": "same-key"}

    assert (await client.post("/jobs", json=body, headers=auth)).status_code == 201
    assert (await client.post("/jobs", json=body, headers=auth)).status_code == 200
    assert (await client.post("/jobs", json=body, headers=auth)).status_code == 429


async def test_a_broken_limiter_fails_open(client, auth, monkeypatch):
    """If Redis is unreachable the enqueue fails anyway; a misleading 429 would
    only obscure the real error."""
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)

    class Broken:
        async def consume(self, *args, **kwargs):
            raise RuntimeError("redis is down")

    app.dependency_overrides[get_rate_limiter] = lambda: Broken()
    try:
        for _ in range(3):
            response = await client.post("/jobs", json=EMAIL, headers=auth)
            assert response.status_code == 201
    finally:
        app.dependency_overrides.pop(get_rate_limiter, None)


async def test_the_configured_defaults_are_the_requested_limits():
    assert settings.rate_limit_per_minute == 100
    assert settings.rate_limit_per_hour == 1000
