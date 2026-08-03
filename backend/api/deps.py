import logging

from fastapi import Depends, HTTPException, Request, status

from backend.auth import get_current_user
from backend.config import settings
from backend.queue import JobQueue
from backend.ratelimit import RateLimiter
from backend.queue import now_ms

logger = logging.getLogger("ejobby.api.ratelimit")


def get_queue(request: Request) -> JobQueue:
    return request.app.state.queue


def get_rate_limiter(queue: JobQueue = Depends(get_queue)) -> RateLimiter:
    return RateLimiter(queue.redis)


async def enforce_submission_rate_limit(
    user: str = Depends(get_current_user),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> None:
    """Bound how fast one user can create jobs.

    Applied only to submission, not to reads or to the lifecycle routes: the point
    is to bound *new work*, and rejecting a cancel because someone submitted too
    much would be exactly backwards.
    """
    if not settings.rate_limit_enabled:
        return

    try:
        decision = await limiter.consume(
            user,
            per_minute=settings.rate_limit_per_minute,
            per_hour=settings.rate_limit_per_hour,
            now_ms=now_ms(),
        )
    except Exception:
        # Fail open. The limiter is a guard, not a correctness mechanism, and if
        # Redis is genuinely down the enqueue a few lines later fails anyway —
        # better that error than a misleading 429.
        logger.warning("rate limiter unavailable, allowing request", exc_info=True)
        return

    if decision.allowed:
        return

    logger.warning(
        "submission rate limited",
        extra={
            "user": user,
            "scope": decision.scope,
            "minute_count": decision.minute_count,
            "hour_count": decision.hour_count,
            "retry_after_s": decision.retry_after_s,
        },
    )
    limit = (
        settings.rate_limit_per_minute
        if decision.scope == "minute"
        else settings.rate_limit_per_hour
    )
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=(
            f"Submission rate limit exceeded: {limit} jobs per {decision.scope}. "
            f"Retry in {decision.retry_after_s}s."
        ),
        headers={
            "Retry-After": str(decision.retry_after_s),
            "X-RateLimit-Limit": str(limit),
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Scope": decision.scope,
        },
    )
