# Architecture

> The **shape** of the system: components, boundaries, and how requests/data flow.
> Traces back to [REQUIREMENTS.md](REQUIREMENTS.md).

## 1. Context

```
┌────────┐      ┌──────────────┐      ┌────────────────┐
│ Client │ ───▶ │ API (FastAPI)│ ───▶ │ Queue (Redis)  │
└────────┘      └──────┬───────┘      └───────┬────────┘
                       │                      │
                       ▼                      ▼
                ┌──────────────┐      ┌────────────────┐
                │ DB (Postgres)│ ◀─── │ Worker         │
                │  (state)     │      │ Processes      │
                └──────────────┘      └────────────────┘
```

The API and workers are separate processes that share state through Postgres (source
of truth) and coordinate work through Redis (transport). Clients only ever talk to
the API.

## 2. Components

### 2.1 API service (FastAPI, Python 3.12)
- **Responsibility:** Authenticate requests; validate and persist job submissions;
  enqueue work; serve status/list/cancel/retry/health.
- **Inputs:** HTTP/JSON from clients (JWT-authenticated).
- **Outputs:** Rows written to Postgres; job ids pushed to Redis; JSON responses.
- **Dependencies:** Postgres, Redis.
- **Scaling:** Stateless — run N replicas behind a load balancer.

### 2.2 Queue (Redis)
- **Responsibility:** Hold references to jobs that are ready or scheduled to run;
  provide priority ordering, delayed delivery, and crash-recovery leases.
- **Key structures** (see [DESIGN.md](DESIGN.md) §4):
  - Ready set — pending jobs ordered by priority.
  - Scheduled/backoff set — jobs keyed by "run-at" timestamp.
  - Processing set — in-flight jobs with a lease/visibility timeout for recovery.
- **Note:** Redis holds *job ids / lightweight envelopes*, not the source-of-truth
  state. Postgres is authoritative.

### 2.3 Worker processes (Python 3.12, custom consumer)
- **Responsibility:** Claim the next ready job, execute the registered handler for
  its `type`, stream progress, persist result/error, and handle retry scheduling.
- **Inputs:** Job ids leased from Redis; job rows from Postgres.
- **Outputs:** Updated job state/result/logs in Postgres; re-enqueue on retry.
- **Dependencies:** Postgres, Redis.
- **Scaling:** Run M worker processes; each competes for jobs. No sticky assignment.

### 2.4 Scheduler (thread/loop inside worker or a dedicated process)
- **Responsibility:** Move jobs whose `scheduled_at` / backoff time has arrived from
  the scheduled set into the ready set; requeue expired leases (crash recovery).
- **Inputs:** Redis scheduled/processing sets and the clock.
- **Outputs:** Promotions into the ready set.

### 2.7 Reconciler (`backend/reconciler.py`)
- **Responsibility:** Answer one question — does every job Postgres calls runnable have a
  Redis entry? Re-enqueue anything missing. Also recovers `processing` jobs whose lease
  vanished, where there is nothing left to expire and the normal reclaim path can never
  fire.
- **Runs:** once at worker startup (when a Redis wipe is usually discovered), then every
  `RECONCILE_INTERVAL` (60s) from the scheduler loop.
- **Safety:** only enqueues ids absent from Redis, and `ZADD` on an existing member
  updates its score rather than duplicating, so concurrent submits and multiple
  reconcilers are harmless. Terminal jobs are never resurrected.
- **Limitation:** a `pending` job mid-backoff kept its retry time only in Redis, so that
  delay is unrecoverable — it is re-queued to run now. Running early beats never running.

### 2.5 Database (Postgres)
- **Responsibility:** Authoritative store of job state, payloads, results, errors,
  attempt counts, timestamps, and job logs.
- See [DATA_MODEL.md](DATA_MODEL.md).

### 2.6 Web UI (Next.js + React + Chakra)
- **Responsibility:** Operator/client console. Dashboard (default post-login screen) with
  stat cards, status/type charts, and a scrollable job list with per-job retry/cancel;
  job-creation modal; job detail with result/error/logs.
- **Inputs:** `GET /stats`, `GET /jobs`, `GET /jobs/{id}` — polled on an interval.
- **Outputs:** `POST /jobs`, `POST /jobs/{id}/cancel|retry`.
- **Dependencies:** API only — no direct Postgres or Redis access.
- See [DESIGN.md](DESIGN.md) §3.5.

## 3. Runtime flows

### 3.1 Submit → execute → complete
1. Client `POST /jobs` with JWT. API validates, checks idempotency key.
2. API writes a `pending` (or `scheduled`) job row to Postgres.
3. API pushes the job id into the Redis ready set (or scheduled set if future-dated).
4. A worker leases the highest-priority ready job (moves it to the processing set).
5. Worker loads the job from Postgres, sets `processing` + `started_at`, runs the handler.
6. On success: worker writes `result`, sets `completed`, `completed_at`; removes lease.

### 3.2 Failure → backoff retry → permanent failure
1. Handler raises. Worker increments `attempts`, appends an error log.
2. If `attempts < max_attempts`: compute backoff delay, set status back to `pending`,
   place job in the Redis scheduled set with run-at = now + delay.
3. Scheduler later promotes it to the ready set; another worker picks it up.
4. If `attempts == max_attempts`: set `failed`, persist `error`. Job stays terminal
   until a manual `POST /jobs/{id}/retry`.

### 3.3 Cancel
1. Client `POST /jobs/{id}/cancel`. Allowed only from `pending`/`scheduled`.
2. API sets `cancelled` in Postgres and removes the id from the Redis ready/scheduled
   set. Jobs already `processing` cannot be cancelled (return conflict).

### 3.4 Scheduled execution
1. Job submitted with `scheduled_at` in the future → stored `scheduled`, placed in the
   Redis scheduled set.
2. Scheduler promotes it to `pending`/ready when the time arrives; flow continues as §3.1.

## 4. Data & state

- **Source of truth:** Postgres. Every state transition is persisted there.
- **Transport/coordination:** Redis (ready, scheduled, processing sets).
- **Recovery:** If a worker dies mid-job, its lease expires; the scheduler returns the
  job to the ready set. Combined with idempotency keys this gives at-least-once execution.
- **Reconciliation:** Lease expiry only helps while Redis still holds the lease. If Redis
  itself loses data — a crash, a restart (it has no volume), or an `enqueue` that failed
  after the row was already committed — the affected jobs stay `pending`/`scheduled` in
  Postgres and become invisible to every worker, because claiming only reads
  `jobs:ready`. The reconciler (§2.7) rebuilds Redis from Postgres and is what actually
  makes "Redis is reconstructable from Postgres" true rather than aspirational.

See [DATA_MODEL.md](DATA_MODEL.md) for schemas.

## 5. Cross-cutting concerns

- **Concurrency / scaling:** Stateless API replicas; competing-consumer workers.
  Priority via Redis sorted-set scores.
- **Delivery semantics:** At-least-once. Handlers should be idempotent; submission
  dedup via `idempotency_key`.
- **Error handling & retries:** Exponential backoff (immediate → 30s → 2m → …) capped
  at `max_attempts`, then permanent `failed`. See [DESIGN.md](DESIGN.md) §5.
- **Observability:** Structured logs, per-job `job_logs` rows, `/health` queue stats.
- **Security & authz:** JWT bearer on all endpoints except `/health` and token issuance.

## 6. Deployment

- **docker-compose** services: `api`, `worker` (scalable via `--scale worker=N`),
  `web`, `postgres`, `redis`.
- Configuration via environment variables (DB URL, Redis URL, JWT secret, worker
  concurrency, backoff schedule).

## 7. Trade-offs & alternatives

- Custom Redis consumer vs. Celery/RQ — chosen for full control over the priority +
  scheduled + custom-lifecycle model. Rationale in [DECISIONS.md](DECISIONS.md).
- Postgres as source of truth (not Redis) — durability and rich querying for the list
  endpoint, at the cost of an extra write per transition.

See [DECISIONS.md](DECISIONS.md).
