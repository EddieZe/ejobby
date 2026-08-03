"""Redis queue: ready / scheduled / processing sorted sets.

Redis holds job IDs only — Postgres is the source of truth for job state.

    jobs:ready       score = -priority * PRIORITY_SCALE + enqueued_at_ms
    jobs:scheduled   score = run-at epoch ms
    jobs:processing  score = lease expiry epoch ms

Claiming pops the lowest-scoring ready member and records a lease in one atomic
Lua call. Doing it as two commands would let two workers claim the same job, or
lose the job entirely if the worker died between them.
"""

from __future__ import annotations

import time
from typing import Any

import redis.asyncio as redis

from backend.config import settings

READY_KEY = "jobs:ready"
SCHEDULED_KEY = "jobs:scheduled"
PROCESSING_KEY = "jobs:processing"

# Priority dominates the score; enqueue time (~1.7e12 ms) breaks ties so equal
# priorities run FIFO. With priority bounded to +/-100 the largest magnitude is
# 100 * 1e13 + 1.7e12 ~= 1.0e15, comfortably inside float64's exact-integer
# range (2^53 ~= 9.0e15). Raising MAX_PRIORITY past ~800 would start losing
# millisecond precision and break FIFO ordering within a priority.
PRIORITY_SCALE = 1e13

# KEYS[1]=ready KEYS[2]=processing ARGV[1]=lease expiry ms
_CLAIM_LUA = """
local popped = redis.call('ZPOPMIN', KEYS[1])
if #popped == 0 then
    return nil
end
redis.call('ZADD', KEYS[2], ARGV[1], popped[1])
return popped[1]
"""

# Move one member from a source set into ready, but only if it is still there.
# The ZREM guard means two schedulers racing on the same job promote it once.
# KEYS[1]=source KEYS[2]=ready ARGV[1]=member ARGV[2]=ready score
_MOVE_LUA = """
if redis.call('ZREM', KEYS[1], ARGV[1]) == 1 then
    redis.call('ZADD', KEYS[2], ARGV[2], ARGV[1])
    return 1
end
return 0
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def encode_member(job_id: str, priority: int) -> str:
    """Queue members carry priority so promotion can rescore without hitting Postgres."""
    return f"{job_id}|{priority}"


def decode_member(member: str) -> tuple[str, int]:
    job_id, _, priority = member.rpartition("|")
    return job_id, int(priority)


def ready_score(priority: int, at_ms: int | None = None) -> float:
    return -priority * PRIORITY_SCALE + (at_ms if at_ms is not None else now_ms())


class JobQueue:
    def __init__(self, client: redis.Redis) -> None:
        self.redis = client
        self._claim = client.register_script(_CLAIM_LUA)
        self._move = client.register_script(_MOVE_LUA)

    @classmethod
    def from_url(cls, url: str | None = None) -> "JobQueue":
        return cls(redis.from_url(url or settings.redis_url, decode_responses=True))

    async def close(self) -> None:
        await self.redis.aclose()

    # -- enqueue ---------------------------------------------------------

    async def enqueue_ready(self, job_id: str, priority: int) -> None:
        member = encode_member(job_id, priority)
        await self.redis.zadd(READY_KEY, {member: ready_score(priority)})

    async def enqueue_at(self, job_id: str, priority: int, run_at_ms: int) -> None:
        member = encode_member(job_id, priority)
        await self.redis.zadd(SCHEDULED_KEY, {member: run_at_ms})

    # -- claim / release -------------------------------------------------

    async def claim(self) -> tuple[str, int] | None:
        """Atomically take the highest-priority ready job and lease it."""
        expiry = now_ms() + settings.lease_timeout * 1000
        member = await self._claim(keys=[READY_KEY, PROCESSING_KEY], args=[expiry])
        if member is None:
            return None
        return decode_member(member)

    async def ack(self, job_id: str, priority: int) -> None:
        """Release the lease once a job reaches a resting state."""
        await self.redis.zrem(PROCESSING_KEY, encode_member(job_id, priority))

    async def extend_lease(self, job_id: str, priority: int) -> None:
        """Keep a long-running job from being reclaimed while it is still alive."""
        expiry = now_ms() + settings.lease_timeout * 1000
        await self.redis.zadd(
            PROCESSING_KEY, {encode_member(job_id, priority): expiry}, xx=True
        )

    # -- scheduler -------------------------------------------------------
    #
    # Finding due members and moving them are separate steps on purpose. The
    # caller resets Postgres to 'pending' between the two, so a crash mid-way
    # leaves the job still in its source set and the next tick simply retries.
    # Moving first would risk a job sitting in ready while Postgres still says
    # 'scheduled'/'processing', which the claim guard would silently drop.

    async def due_scheduled(self, limit: int = 100) -> list[tuple[str, int]]:
        members = await self.redis.zrangebyscore(
            SCHEDULED_KEY, "-inf", now_ms(), start=0, num=limit
        )
        return [decode_member(m) for m in members]

    async def expired_leases(self, limit: int = 100) -> list[tuple[str, int]]:
        members = await self.redis.zrangebyscore(
            PROCESSING_KEY, "-inf", now_ms(), start=0, num=limit
        )
        return [decode_member(m) for m in members]

    async def move_to_ready(self, source_key: str, job_id: str, priority: int) -> bool:
        member = encode_member(job_id, priority)
        moved = await self._move(
            keys=[source_key, READY_KEY], args=[member, ready_score(priority)]
        )
        return bool(moved)

    # -- misc ------------------------------------------------------------

    async def remove(self, job_id: str, priority: int) -> None:
        member = encode_member(job_id, priority)
        await self.redis.zrem(READY_KEY, member)
        await self.redis.zrem(SCHEDULED_KEY, member)

    # -- reconciliation --------------------------------------------------

    async def queued_ids(self) -> set[str]:
        """Every job id Redis knows about, across all three sets.

        Anything Postgres calls runnable but that is missing from this set is
        invisible to workers, because claiming only ever reads `jobs:ready`.
        """
        pipe = self.redis.pipeline()
        for key in (READY_KEY, SCHEDULED_KEY, PROCESSING_KEY):
            pipe.zrange(key, 0, -1)
        results = await pipe.execute()
        return {decode_member(m)[0] for members in results for m in members}

    async def leased_ids(self) -> set[str]:
        members = await self.redis.zrange(PROCESSING_KEY, 0, -1)
        return {decode_member(m)[0] for m in members}

    async def stats(self) -> dict[str, Any]:
        pipe = self.redis.pipeline()
        pipe.zcard(READY_KEY)
        pipe.zcard(SCHEDULED_KEY)
        pipe.zcard(PROCESSING_KEY)
        ready, scheduled, processing = await pipe.execute()
        return {"ready": ready, "scheduled": scheduled, "processing": processing}

    async def ping(self) -> bool:
        try:
            return bool(await self.redis.ping())
        except Exception:
            return False
