# Design Decisions

## 1. Job Pickup Strategy

**Approach chosen:** Competing consumers over Redis sorted sets. Workers atomically
claim the next ready job with a Lua script that pops the lowest-score member of
`jobs:ready` and adds it to `jobs:processing` with a lease expiry, in one round trip.
Redis holds only job IDs; the worker then loads the full job row from Postgres, which
remains the source of truth. Workers block/poll on the ready set rather than being
assigned work by a dispatcher.

**Why:** Pop-and-lease must be a single atomic operation, otherwise two workers can
claim the same job in the window between reading and removing it. A Lua script runs
atomically inside Redis, so no distributed lock is needed. Competing consumers means
scaling is just running more worker processes — no partition assignment, no rebalancing,
and no coordinator to become a single point of failure.

**Trade-offs:**
- *Gained:* Linear horizontal scaling, no coordinator, atomic claim without locks,
  durable state in Postgres with rich queryability for the list/filter endpoint.
- *Gave up:* An extra Postgres read per job (Redis carries only the ID), and an extra
  write per state transition. Also gave up exactly-once — a claimed job whose lease
  expires will be re-run, so handlers must be idempotent. Redis becomes a hard runtime
  dependency, though its contents are reconstructable from Postgres.

---

## 2. Worker Crash Recovery

**Approach chosen:** Lease-based recovery (visibility timeout). Claiming a job moves it
into a `jobs:processing` sorted set scored by lease expiry (`now + LEASE_TIMEOUT`). A
long-running worker heartbeats by extending its lease. A scheduler tick scans for
members whose expiry has passed and moves them back to `jobs:ready`. Acking on
completion or terminal failure removes the job from `jobs:processing`.

**Why:** A crashed worker cannot clean up after itself, so recovery has to be driven
externally by something that notices absence. A lease encodes "this job is claimed, but
only until time T" — no liveness protocol, no worker registry, no heartbeat table to
garbage-collect. Expiry is the only signal needed, and the scheduler tick is a single
`ZRANGEBYSCORE`.

**What happens if worker crashes mid-job:**
1. Worker claims job → job is in `jobs:processing` with expiry `now + 600s`; Postgres
   row is `processing` with `started_at` set.
2. Worker dies. Nothing is cleaned up; the job row stays `processing` and the lease
   entry remains.
3. Up to `LEASE_TIMEOUT` passes with no heartbeat extension.
4. Scheduler tick finds the expired lease, moves the ID back to `jobs:ready`, and resets
   the Postgres row to `pending`.
5. Another worker claims and re-executes it. `attempts` is **not** incremented — a crash
   is infrastructure failure, not a handler failure, so it should not burn a retry.
6. The job completes normally, or fails through the usual retry path.

The cost is that recovery latency is bounded by `LEASE_TIMEOUT`: a job can sit stalled
for up to ~10 minutes before being reclaimed. Shortening it speeds recovery but risks
reclaiming jobs that are merely slow, causing concurrent duplicate execution. This is
the core reason handlers must be idempotent — under at-least-once delivery, a slow job
and a dead job are indistinguishable from the outside.

**Lease expiry is not enough on its own.** It only works while Redis still holds the
lease. Three things defeat it: Redis crashing, Redis restarting (it has no volume, so it
comes back empty), and an `enqueue` that fails after the job row was already committed —
the API writes to Postgres first, so a Redis blip there leaves a `pending` job that is in
no queue. In all three cases Postgres still knows the job should run, but claiming only
ever reads `jobs:ready`, so no worker will ever see it. This was observed for real: a
Redis restart left **39 jobs** stranded and silently un-runnable.

The fix is a **reconciler** that treats Postgres as authoritative and rebuilds Redis from
it — at worker startup and every 60s thereafter. It only enqueues ids absent from Redis,
and `ZADD` on an existing member updates the score rather than duplicating, so it is safe
to run repeatedly and from every worker at once. It also recovers `processing` jobs whose
lease was lost, where nothing remains to expire.

One thing it cannot restore: a job mid-backoff kept its retry delay only in Redis, so it
gets re-queued to run immediately. Running early is the lesser evil against never running.

**Fencing the reclaimed worker.** Lease expiry does not mean the old worker is dead —
it may just be wedged (GC pause, or partitioned from Redis so its heartbeat lapsed).
When it wakes up it will happily finish its handler and write a result to a job that
now belongs to somebody else, marking it `completed` while the new worker is still
running. A lease alone cannot prevent this, because the write goes to Postgres and the
lease lives in Redis.

So every claim mints a `run_token` (a UUID stored on the job row), and every write made
during that run is guarded by `WHERE run_token = :token`. Reclaiming clears the token,
which invalidates the old worker: its updates match zero rows and are dropped, and it
logs that it was reclaimed rather than silently corrupting state. This is the standard
fencing-token pattern, and it is what makes "at-least-once with idempotent handlers"
actually safe rather than merely likely.

---

## 3. Priority Queue Implementation

**Approach chosen:** A single Redis sorted set (`jobs:ready`) with a composite score
that encodes priority as the primary key and enqueue time as the tiebreaker:

```
score = (-priority * 1e13) + enqueue_timestamp_ms
```

Workers always take the lowest score (`ZPOPMIN`), so higher priority sorts first and,
within the same priority, older jobs go first (FIFO). The `1e13` multiplier is larger
than any realistic millisecond timestamp, so the timestamp can never bleed into the
priority ordering.

**Why:** One sorted set gives ordered pop in O(log N) and keeps the claim atomic in a
single key — which matters because a Lua script touching multiple keys complicates
correctness and rules out Redis Cluster sharding later. The alternative, one Redis list
per priority level, requires workers to poll each list in descending order; that costs
a round trip per empty level, only supports a fixed discrete set of priorities, and
starves low-priority work under sustained high-priority load without extra logic.
Encoding both dimensions in one score gets ordered dequeue with arbitrary integer
priorities and no extra round trips.

**Trade-off:** Strict priority ordering means low-priority jobs can starve if
high-priority work arrives continuously. If that shows up in practice, the fix is aging
— periodically decay the priority component of the score for old jobs — without changing
the data structure.

---

## 4. Retry Backoff Strategy

**Approach chosen:** Exponential backoff with automatic retries, then permanent failure.
On a handler exception the worker increments `attempts` and records the error. If
`attempts < max_attempts`, the job returns to `pending` and its ID is placed in
`jobs:scheduled` with a run-at of `now + delay`; the scheduler promotes it to
`jobs:ready` when due. Once `attempts == max_attempts`, the job is set to `failed`
permanently and stays terminal until someone calls `POST /jobs/{id}/retry`.

Delayed retries reuse the same scheduled-set machinery as future-dated job submissions —
"run this later" is one mechanism, not two.

**Timing:**

| Attempt | Delay before it runs | Formula |
|---------|---------------------|---------|
| 1 | immediate (~0s) | — |
| 2 | 30s | `base` |
| 3 | 2m | `base * factor` |
| 4+ | 8m, 32m, … | `base * factor^(n-2)`, capped |

With `RETRY_BASE_DELAY = 30s` and `RETRY_FACTOR = 4`. Default `max_attempts = 3`, so the
default job gives up ~2.5 minutes after first failure. Jitter is applied to the delay to
avoid a thundering herd — without it, a batch of jobs that fail together on a shared
dependency will retry in lockstep and hammer it at exactly the same instant.

**Why these numbers:** The first retry is immediate because the most common failures are
momentary blips where waiting adds latency for nothing. 30s and 2m are long enough for a
restarting dependency or a rate-limit window to clear, but short enough that the whole
sequence finishes in minutes rather than hours.

**Not everything gets retried.** Handlers raise `NonRetryableError` for failures that
retrying cannot fix — a missing required payload field, malformed input. Those skip the
schedule entirely and go straight to `failed`. Backoff only helps when the cause is
transient; applying it to a permanently bad payload just burns ~2.5 minutes and three
worker slots to reach a conclusion that was available on attempt 1. Unrecognised
exceptions still default to retryable, because wrongly retrying costs less than wrongly
giving up.

**Manual retry resets the counter.** `POST /jobs/{id}/retry` sets `attempts` back to 0
rather than resuming from an exhausted budget — a human retry normally follows a fix, so
it deserves a full set of attempts. The error history survives in `job_logs`.

---

## 5. One Thing I Would Do Differently With More Time

>
> **Users management** - currently it creates JWT token for a hardcoded demo user. 
> Obviously it better to be handled by user management module or manged service for authentication  
