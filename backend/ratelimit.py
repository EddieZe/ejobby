"""Per-user submission rate limiting.

Backpressure on job creation: without it a client can fill Redis and the jobs
table faster than any number of workers can drain them, and the first symptom is
a queue nobody can catch up with.

**Sliding window, not fixed window.** A fixed window lets a caller send the full
allowance at 11:59:59 and again at 12:00:00 — double the limit in one second, at
exactly the moment a retry storm would do it. One sorted set per user holds a
timestamp per request; both the minute and the hour limit are range queries over
the same set.

**Atomic.** Counting and consuming happen in one Lua script. Done as separate
round trips, N concurrent requests all read the same under-limit count and all
proceed — the limit would bound sequential traffic only, which is not the traffic
it exists to bound.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

import redis.asyncio as redis

logger = logging.getLogger("ejobby.ratelimit")

KEY_PREFIX = "ratelimit:jobs"

# KEYS[1] = the user's window set
# ARGV: now_ms, minute_ms, hour_ms, minute_limit, hour_limit, member
# Returns: {allowed, scope, minute_count, hour_count, retry_after_ms}
_CONSUME_LUA = """
local now = tonumber(ARGV[1])
local minute_ms = tonumber(ARGV[2])
local hour_ms = tonumber(ARGV[3])
local minute_limit = tonumber(ARGV[4])
local hour_limit = tonumber(ARGV[5])

-- Anything older than the widest window can never affect a decision again.
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - hour_ms)

local minute_count = redis.call('ZCOUNT', KEYS[1], now - minute_ms, '+inf')
local hour_count = redis.call('ZCARD', KEYS[1])

local function retry_after(window_ms)
    -- The oldest request still inside the window is the one whose expiry frees
    -- the next slot.
    local oldest = redis.call('ZRANGEBYSCORE', KEYS[1], now - window_ms, '+inf',
                              'WITHSCORES', 'LIMIT', 0, 1)
    if #oldest == 0 then return 0 end
    local wait = (tonumber(oldest[2]) + window_ms) - now
    if wait < 0 then return 0 end
    return wait
end

if minute_count >= minute_limit then
    return {0, 'minute', minute_count, hour_count, retry_after(minute_ms)}
end
if hour_count >= hour_limit then
    return {0, 'hour', minute_count, hour_count, retry_after(hour_ms)}
end

-- Only consume once the request is actually allowed. Consuming first would let a
-- rejected request count against the caller and extend its own lockout.
redis.call('ZADD', KEYS[1], now, ARGV[6])
redis.call('PEXPIRE', KEYS[1], hour_ms)
return {1, '', minute_count + 1, hour_count + 1, 0}
"""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    scope: str  # "minute" | "hour" | "" when allowed
    minute_count: int
    hour_count: int
    retry_after_s: int

    @property
    def limit_description(self) -> str:
        return f"{self.scope} limit" if self.scope else "within limits"


class RateLimiter:
    def __init__(self, client: redis.Redis) -> None:
        self.redis = client
        self._consume = client.register_script(_CONSUME_LUA)

    async def consume(
        self, identity: str, *, per_minute: int, per_hour: int, now_ms: int
    ) -> RateLimitDecision:
        # Timestamp alone is not unique enough: two requests in the same
        # millisecond would collide as the same member and ZADD would overwrite
        # rather than add, silently undercounting.
        member = f"{now_ms}:{uuid.uuid4().hex[:12]}"

        allowed, scope, minute_count, hour_count, retry_ms = await self._consume(
            keys=[f"{KEY_PREFIX}:{identity}"],
            args=[now_ms, 60_000, 3_600_000, per_minute, per_hour, member],
        )

        return RateLimitDecision(
            allowed=bool(allowed),
            scope=scope if isinstance(scope, str) else scope.decode(),
            minute_count=int(minute_count),
            hour_count=int(hour_count),
            # Round up: a Retry-After of 0 invites an immediate retry that is
            # still inside the window.
            retry_after_s=max(1, -(-int(retry_ms) // 1000)) if not allowed else 0,
        )

    async def usage(self, identity: str) -> dict[str, int]:
        """Current counts without consuming, for diagnostics."""
        return {
            "minute": await self.redis.zcount(
                f"{KEY_PREFIX}:{identity}", "-inf", "+inf"
            ),
        }

    async def reset(self, identity: str) -> None:
        await self.redis.delete(f"{KEY_PREFIX}:{identity}")
