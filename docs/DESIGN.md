# Design

> The **how**: detailed component design, interfaces, and APIs that implement the
> architecture. Bridges [ARCHITECTURE.md](ARCHITECTURE.md) and the code.

## 1. Summary

FastAPI service exposing a job API backed by Postgres, with a Redis-based queue and a
pool of custom Python worker processes. Redis provides priority ordering, delayed
delivery for scheduling/backoff, and lease-based crash recovery. Postgres is the
source of truth for all job state.

## 2. Public API / Interfaces

All endpoints return JSON. All except `/health` and `/auth/token` require
`Authorization: Bearer <jwt>`. Errors use a consistent envelope (see §5).

### 2.1 `POST /auth/token` — obtain a JWT
- **Request:** `{ "username": "...", "password": "..." }`
- **Response:** `{ "access_token": "...", "token_type": "bearer", "expires_in": 3600 }`
- **Errors:** `401` invalid credentials.

### 2.2 `POST /jobs` — submit a new job  *(FR-1)*
- **Request:**
  ```json
  {
    "type": "send_email",
    "payload": { "...": "..." },
    "priority": 5,
    "max_attempts": 3,
    "scheduled_at": "2026-08-02T12:00:00Z",
    "idempotency_key": "optional-string"
  }
  ```
  `priority`, `max_attempts`, `scheduled_at`, `idempotency_key` optional.
- **Response:** `201` with the Job representation ([DATA_MODEL.md](DATA_MODEL.md) §5).
  Status is `scheduled` if `scheduled_at` is future, else `pending`.
- **Behavior:** If `idempotency_key` matches an existing job, returns that job (`200`)
  instead of creating a new one (FR-10).
- **Errors:** `400` unknown `type` / invalid payload; `401`.

### 2.3 `GET /jobs/{id}` — status, result, or error  *(FR-2)*
- **Response:** `200` Job representation. `result` set when `completed`; `error` set
  when `failed`/retrying; `progress` reflects live progress while `processing`.
- **Errors:** `404` unknown id; `401`.

### 2.4 `GET /jobs` — list with filters  *(FR-3)*
- **Query params:** `status`, `type`, `limit` (default 50), `offset` / `cursor`,
  `order` (default `created_at desc`).
- **Response:** `{ "items": [Job, ...], "total": N, "limit": .., "offset": .. }`.

### 2.5 `POST /jobs/{id}/cancel` — cancel pending/scheduled  *(FR-4)*
- **Response:** `200` updated Job (`cancelled`).
- **Errors:** `409` if job is `processing` or already terminal; `404`; `401`.

### 2.6 `POST /jobs/{id}/retry` — retry a failed job  *(FR-5)*
- **Response:** `200` updated Job (`pending`). Re-queues the job; attempt policy per §5.
- **Errors:** `409` if job is not `failed`; `404`; `401`.

### 2.7 `GET /jobs/{id}/logs` — job logs  *(FR-12, optional)*
- **Response:** `{ "items": [JobLog, ...] }` ordered by `created_at`.

### 2.7a Dead-letter triage  *(FR-19a … FR-19e)*

The dead-letter queue is a **view over failed jobs**, not a second store. Copying rows
into their own table would mean two places to keep in step — the same drift the
`run_token` fencing exists to prevent — and would orphan the existing retry, logs and
error history. So "in the DLQ" is just `status = 'failed'`, and triage state is one
extra column, `archived_at`.

- `GET /jobs?status=failed&archived=false` — needs review (untriaged failures)
- `GET /jobs?status=failed&archived=true` — reviewed and set aside
- `POST /jobs/dead-letters/retry` — re-queue; clears `error` and `archived_at`, resets
  `attempts` to 0
- `POST /jobs/dead-letters/archive` / `.../unarchive` — set or clear triage state
- `POST /jobs/dead-letters/purge` — **permanently delete**, archived rows only

Each takes `{ids?, type?, archived?}`. `ids` wins when present; otherwise the filter
applies. All are scoped server-side to `status = 'failed'`, so no bulk call can reach a
live job however the client phrases the request.

**Safety properties**, each pinned by a test in `tests/test_dead_letters.py`:
- Purge only ever reaches jobs that are *both* failed *and* already archived — a
  failure nobody has triaged cannot be deleted, even if named explicitly by id.
- Bulk retry returns the rows the `UPDATE` actually flipped, and the caller enqueues
  exactly that set. A second concurrent retry flips nothing and enqueues nothing, so a
  job can never land in the ready set twice.
- Every bulk write is bounded to `BULK_LIMIT` (1000) rows via an `IN (SELECT … LIMIT)`
  subquery, so one click cannot lock the table. The response sets `capped` when more
  rows still match.
- Archiving is reversible and never touches `job_logs`; purge relies on
  `ON DELETE CASCADE` to take the logs with the job.

`GET /stats` reports `dead_letters: {total, unarchived}`. `unarchived` is the actionable
number — the Failed stat card counts every failure ever recorded, which stops being
useful the moment triage starts, so the UI badges the tab with `unarchived` instead.

**UI** — a second tab inside the jobs card, with a Needs review / Archived toggle, row
checkboxes, and a bulk action bar. An empty selection means "everything matching the
current filter", and the bar says which it is. Purge sits behind a confirmation dialog
whose least-destructive action is focused by default.

*Not built:* grouping by error signature. 200 identical failures still read as 200 rows
rather than one problem with a count.

### 2.8 `GET /health` — health + queue statistics  *(FR-6)*
- **Response:**
  ```json
  {
    "status": "ok",
    "db": "ok",
    "redis": "ok",
    "queue": { "pending": 12, "scheduled": 3, "processing": 4, "failed": 1 }
  }
  ```
- **Auth:** none (used by orchestrators/load balancers).

### 2.9 `GET /stats` — aggregate job statistics  *(FR-18)*
Backs the dashboard cards and charts. Distinct from `/health`: that one is an
unauthenticated liveness probe for orchestrators, this one is authenticated application
data and may grow filters.
- **Query params:** `since` (optional, ISO-8601) to scope counts to a window.
- **Response:**
  ```json
  {
    "total": 1432,
    "by_status": { "scheduled": 3, "pending": 12, "processing": 4,
                   "completed": 1390, "failed": 21, "cancelled": 2 },
    "by_type":   { "email": 900, "webhook": 300, "report": 150, "batch": 82 },
    "dead_letters": { "total": 21, "unarchived": 4 },
    "watermark": "2026-08-03T12:22:11.639454Z"
  }
  ```
  `watermark` is `max(jobs.updated_at)`; with `total` it lets a client skip
  re-fetching the job list when nothing has changed (see §3.5).
- **Implementation:** single grouped query per dimension (`GROUP BY status`,
  `GROUP BY type`), served from the indexes in [DATA_MODEL.md](DATA_MODEL.md) §2.1. Every
  status key is always present (zero-filled) so the client never has to special-case a
  missing bucket.
- **Errors:** `401`.

## 3. Internal design

### 3.1 API layer (`backend/api`)
- **Responsibility:** Routing, JWT auth dependency, request/response schemas
  (Pydantic), input validation, idempotency check, transaction boundaries.
- **Key pieces:** routers per resource; `get_current_user` dependency; `JobService`
  for business logic (create/list/cancel/retry).

### 3.2 Job service / repository (`backend/services`, `backend/repositories`)
- **Responsibility:** Encapsulate Postgres access and enqueue logic so API and workers
  share one code path for state transitions.
- **Key functions:** `create_job`, `enqueue(job)`, `claim_next()`, `mark_processing`,
  `mark_completed`, `mark_failed`, `schedule_retry`, `cancel`.

### 3.3 Handler registry (`backend/handlers`)
- **Responsibility:** Map `type` → callable `handler(payload, ctx) -> result`.
  `ctx` exposes `report_progress(pct)` and `log(level, msg, meta)`.
- Adding a job type = register a handler. Unknown types are rejected at submit time.

**v1 job types.** All four are *simulated* — they sleep instead of doing real I/O. Their
purpose is to exercise the queue, retry, and progress machinery end to end.

| Type | Duration | Behavior | Result |
|------|----------|----------|--------|
| `email` | sleep 1–3s | Simulates sending an email. Always succeeds. | `{ "message_id": "msg_<uuid>", "to": "..." }` |
| `webhook` | sleep 1–2s | Simulates calling an external webhook. **80% success / 20% failure**, to exercise the retry path (FR-9). | success: `{ "status_code": 200, "url": "..." }` · failure: raises `WebhookError` |
| `report` | sleep 3–5s | Simulates report generation. Always succeeds. | `{ "file_url": "https://.../reports/<uuid>.pdf", "rows": N }` |
| `batch` | ~`delay` per item | Processes `payload.items` sequentially with a small delay each, calling `ctx.report_progress()` after each item (FR-11). | `{ "total": N, "succeeded": N, "failed": N, "results": [...] }` |

**Payloads**
```jsonc
// email
{ "to": "user@example.com", "subject": "Hi", "body": "..." }
// webhook
{ "url": "https://example.com/hook", "method": "POST", "body": { } }
// report
{ "report_type": "monthly_sales", "range": { "from": "...", "to": "..." } }
// batch
{ "items": [ {...}, {...} ], "item_delay_ms": 200 }
```

**Notes**
- `webhook`'s failure is random, so a submitted webhook job may succeed on attempt 1 or
  burn through all `max_attempts`. Both outcomes are expected — that is the point of the
  type. For deterministic tests, the failure rate is overridable via config/seed
  (`WEBHOOK_FAILURE_RATE`) so a test can force 0% or 100%.
- `batch` is the only type that reports partial progress. It computes
  `progress = floor(done / total * 100)` after each item. Progress writes are throttled
  (see §8) so a 10,000-item batch does not issue 10,000 UPDATEs.
- On retry, `batch` restarts from the first item — per-item checkpointing is not in v1,
  so batch handlers must be idempotent per item.

### 3.4 Worker (`backend/worker`)
- **Responsibility:** Main loop — lease a job, run its handler, persist outcome, handle
  retry/backoff. Runs handler with a timeout; catches exceptions into the retry path.

### 3.5 Web UI (`frontend/` — Next.js + React + Chakra)

**Routes**

| Route | Purpose | Auth |
|-------|---------|------|
| `/login` | Obtain a JWT via `POST /auth/token` | public |
| `/` | **Dashboard** — default landing after login (FR-19) | required |
| `/jobs/{id}` | Job detail: payload, result/error, progress, logs | required |

Nav shell exposes a `Dashboard` link that routes to `/`. Unauthenticated access to a
protected route redirects to `/login`; a `401` from any call (including background polls)
clears the token and redirects rather than failing silently (FR-26).

**Dashboard layout** — three rows, top to bottom:

1. **Stat cards** (FR-20) — Total, Pending, Processing, Completed, Failed. Sourced from
   `GET /stats.by_status`; Total from `.total`. Chakra `Stat` in a responsive
   `SimpleGrid` (5 across on desktop, wrapping on narrow screens).
2. **Charts** (FR-21) — donut of `by_status`, bar chart of `by_type`, side by side on
   desktop and stacked on mobile. Both read the same `GET /stats` response as the cards,
   so cards and charts can never disagree. Each renders an explicit empty state when all
   counts are zero. Rendered as inline SVG/CSS rather than a charting library: two charts
   of four to six marks do not justify the dependency, and hand-rolling keeps both
   themes under our control.

   **Status donut.** Status colours are fixed per status and reused everywhere in the UI
   (list badges included) so a colour means one thing app-wide. The palette was run
   through an all-pairs colour-vision validator in both modes. A six-slot *categorical*
   palette cannot pass, and no reassignment fixes it: deuteranopia collapses the
   red/green/orange axis, and `completed`=green / `failed`=red are conventions worth
   more than a passing score. This is a *status* palette, which is exempt from the
   categorical checks on condition that it never encodes by colour alone. So the donut
   ships all of:
   - a legend giving every segment its name, count and share (this is also the chart's
     table view);
   - direct labels on segments with room for them (≥10% share), never on all of them;
   - a hover tooltip and an `aria-label` naming every segment and count;
   - zero-count statuses omitted, so 3–4 segments render in practice rather than 6;
   - a 2px surface gap between fills instead of borders.

   The residual weak pair is `failed` vs `cancelled` under deuteranopia; both always
   carry a text label, so they are never distinguished by hue alone.

   **Type bar chart.** One series over nominal categories, so every bar takes the *same*
   colour. A hue per bar would double-encode length as colour and spend the only free
   channel on information the bar already shows; identity comes from the axis label.
   Deliberately not a status hue — these bars are not a state. Values sit outside the
   bar end so a short bar can never clip its own label.
3. **Job list** (FR-22) — scrollable, fixed-height region (the list scrolls, not the
   page) fed by `GET /jobs`. Columns: type, status badge, priority, attempts
   (`n/max`), progress bar (batch jobs while processing), created-at, actions.

   **Loaded-vs-total indicator.** The tab carries a badge reading `50 / 199` while
   the list is truncated and just `199` once everything is loaded — showing
   `199 / 199` would be noise. The total is the count *matching the current
   filters*, which `GET /jobs` already returns, so filtering narrows both numbers
   together. Without this the cap was invisible: the table simply looked like the
   whole dataset.

   **Lazy loading.** Pages of 50 are appended when the scroll position comes within
   120px of the end, with a `Load next` button beside the footer count as well —
   scroll-triggered loading alone is unreachable by keyboard.

   Two things this has to get right:
   - *Polling must not discard loaded pages.* The 3s poll re-fetches everything
     currently on screen (bounded by the API's 200-row page cap) and replaces the
     head, keeping any rows loaded beyond that. Naively re-fetching page one would
     throw away every appended page on the next tick.
   - *Offset pagination drifts on a live dataset.* Rows are ordered
     `created_at desc`, so a job created between two page fetches shifts every
     later offset. Results are de-duplicated by id, which prevents a row appearing
     twice, but a row can still be skipped. The real fix is keyset pagination on
     `(created_at, id)` — `GET /jobs` documents a `cursor` param that was never
     implemented. Not built.

**Per-job actions** (FR-23) — enablement is derived from status, single source of truth:

| Action | Enabled when | Result |
|--------|--------------|--------|
| Retry | `status === failed` | `POST /jobs/{id}/retry` |
| Cancel | `status ∈ {pending, scheduled}` | `POST /jobs/{id}/cancel` |
| View | always | navigate to `/jobs/{id}` |

Disabled buttons carry a tooltip explaining why. The client-side guard is a UX
affordance only — the API enforces the same rules and returns `409`, which the UI
surfaces as a toast and then refetches (the row may simply be stale, e.g. a job that got
claimed between poll and click).

**Job creation modal** (FR-24) — client-settable fields only; everything else is
server-owned (`id`, `status`, `attempts`, `progress`, `error`, `result`, timestamps) and
must not appear as inputs.

| Field | Control | Required | Default |
|-------|---------|----------|---------|
| `type` | Select — `email`, `webhook`, `report`, `batch` | ✓ | — |
| `payload` | Per-type form, driven by the selected type (falls back to a JSON textarea with validation) | ✓ | type-specific template |
| `priority` | Number input | | `0` |
| `max_attempts` | Number input | | `3` |
| `scheduled_at` | "Run later" switch (off by default) revealing a datetime picker clamped to the future | | empty = run now |
| `idempotency_key` | Text, optional | | empty |

Choosing a type swaps the payload form to that type's shape (per §3.3) and pre-fills a
template, so the user is not hand-writing JSON for the common path. On success the modal
closes and both `GET /stats` and `GET /jobs` refetch so the new job appears immediately
(FR-24).

**Theming** (FR-27, FR-28) — light and dark themes via Chakra's color mode.
`initialColorMode` is `system`, so a first-time visitor gets their OS preference; once
they use the toggle their choice is persisted in `localStorage` and wins from then on.
A toggle button sits at the top-right of the dashboard header, right of `Sign out`.

Two things this constrains in the components:
- No hardcoded `white`/`gray.50` backgrounds or `gray.500` text. Anything not using a
  Chakra semantic default goes through `useColorModeValue`. The sticky table header is
  the one that bites — it needs an opaque background in *both* themes or scrolled rows
  show through it.
- `ColorModeScript` is rendered before the app in `layout.tsx`. Without it the page
  paints in the default theme and then repaints, which is a visible flash for anyone
  whose stored preference is dark.

**Freshness** (FR-25) — jobs change state server-side with no client involvement, so the
dashboard polls on an interval (default 5s, configurable). It fetches `GET /stats` every
tick — the cards and charts need it — but re-fetches `GET /jobs` **only when the server
says something changed.** The job list is the far heavier response (up to 200 rows each
carrying payload, result and error JSON), so skipping it avoids both the transfer and a
full table re-render.

The signal is a **watermark**, not the status counts: `max(jobs.updated_at)` paired with
the row count, returned on `/stats`. Comparing counts would be wrong — a batch job's
progress advancing, or one job entering `processing` as another leaves, changes the list
while leaving every count byte-identical, and the UI would freeze. Any UPDATE moves
`updated_at` (the column carries `onupdate`), an INSERT moves both, and a DELETE moves
the count.

The gate is bypassed on first load, a filter change, returning to a hidden tab, and
immediately after a user action, where waiting for the next poll would feel broken.

Measured on an idle queue: 24 `/stats` and **0** `/jobs` over 35s. With a batch job
reporting progress: 13 `/stats` and 10 `/jobs` over 18s — so live work still streams.

The watermark is global rather than filter-scoped, so a change outside the current
filter triggers a refetch that yields the same rows. That errs toward a wasted request
rather than a stale table, which is the right direction.
Polling pauses when the tab is hidden and resumes with an immediate refetch on focus, to
avoid background tabs generating load indefinitely. Polling was chosen over websockets
for v1 because the API is stateless and horizontally scaled — pushing updates would
require a shared pub/sub fan-out across API replicas, which is not justified at this
scale.

### 3.6 Scheduler (`backend/scheduler`)
- **Responsibility:** Periodically (a) promote due scheduled/backoff jobs to the ready
  set, and (b) reclaim leases past their visibility timeout back to the ready set.

## 4. Queue model (Redis)

Redis keys hold **job ids** (source of truth stays in Postgres):

| Key | Type | Purpose | Score |
|-----|------|---------|-------|
| `jobs:ready` | sorted set | Jobs ready to run, priority-ordered | score = `-priority * 1e13 + enqueue_ts` (higher priority first, FIFO within priority) |
| `jobs:scheduled` | sorted set | Future / backoff jobs | score = run-at epoch ms |
| `jobs:processing` | sorted set | Leased/in-flight jobs for crash recovery | score = lease-expiry epoch ms |

**Claim (worker):** atomically pop the lowest-score member of `jobs:ready` and add it
to `jobs:processing` with a lease expiry — one Lua script, never two commands. As two
commands there is a window where a second worker claims the same job, and a crash
between them loses the job entirely.
**Ack (on completion/failure handling):** remove from `jobs:processing`.
**Scheduler tick:** move members of `jobs:scheduled`/`jobs:processing` whose score ≤ now
into `jobs:ready`.

### 4.1 Concurrency control

Three mechanisms, each covering what the others cannot:

| Mechanism | Where | Protects against |
|-----------|-------|------------------|
| Atomic Lua claim | Redis | Two workers popping the same job; losing a job on crash mid-claim |
| Status guards (`WHERE status = …`) | Postgres | Check-then-act races: claim vs cancel, double retry, duplicate delivery |
| `run_token` fencing | Postgres | A worker whose lease expired writing over the job's new owner |

The Redis claim alone is not enough, because state lives in Postgres: a job can be
legitimately claimed and *then* cancelled. The status guards alone are not enough,
because a wedged worker still holds a valid-looking claim from an earlier run — that
is what the fencing token closes.

Every transition is therefore a compare-and-set that reports whether it won. Callers
branch on that result rather than assuming success: the API turns a lost race into
`409`, and the worker discards its own result if it finds it has been reclaimed.

These properties are covered by `tests/test_concurrency.py`, which runs the races
concurrently against real Postgres and Redis rather than asserting them on paper.

## 4.2 Scheduled execution  *(FR-8 … FR-8c)*

A future-dated job never touches `jobs:ready`. On submit it is stored `scheduled` and
placed in `jobs:scheduled` scored by its run-at epoch ms; the scheduler tick promotes it
only once that score is in the past. Because claiming reads exclusively from
`jobs:ready`, "not yet due" and "not claimable" are the same condition — there is no
separate check a worker could forget.

Promotion latency is bounded by `SCHEDULER_TICK_INTERVAL` (1s), so a job runs at its
scheduled time or up to a tick later, never before.

Past-dated submissions are stored `pending` and run immediately: "scheduled for
yesterday" means now, not never.

**Timezones.** `scheduled_at` is compared against an offset-aware "now", so a naive
timestamp raised `TypeError: can't compare offset-naive and offset-aware datetimes` and
surfaced as a 500. `<input type="datetime-local">` emits exactly that naive form, so
this was reachable from the UI as soon as the field existed. Two changes:

- The API attaches UTC to a naive `scheduled_at` at the schema boundary, so a
  third-party client sending an offsetless timestamp gets a documented interpretation
  rather than an error.
- The web client converts the picker's local wall-clock value to an absolute instant
  (`new Date(value).toISOString()`) before sending, so the API never has to guess a
  timezone for our own UI.

## 5. Retry & backoff  *(FR-9, FR-9a, FR-9b)*

### 5.1 Error taxonomy

Not every failure is worth retrying. The worker branches on the exception type:

| Exception | Retryable? | Examples |
|-----------|-----------|----------|
| `NonRetryableError` | **No** — straight to `failed` | Missing required payload field, malformed input, unknown job type |
| `WebhookError`, other `JobError` | Yes | Remote 5xx, connection refused |
| `asyncio.TimeoutError` | Yes | Handler exceeded `JOB_TIMEOUT` |
| Any other exception | Yes (conservative default) | Unanticipated handler bugs |

Retrying a validation failure cannot succeed — the payload is not going to grow the
missing field two minutes from now. Treating it as retryable costs the full backoff
schedule (~2.5 min at defaults) before reporting a failure that was knowable on
attempt 1, and occupies a worker slot three times to do it. The default is still
"retryable" for unrecognised exceptions, since wrongly retrying is cheaper than
wrongly giving up.

### 5.2 Stored error shape

```json
{ "type": "NonRetryableError", "message": "email job requires a 'to' field",
  "traceback": "…", "attempt": 1, "retryable": false }
```

`retryable: false` is what lets the UI explain why a job stopped at 1 of 3 attempts
instead of looking like it gave up early for no reason.

### 5.3 Schedule

- On handler exception, increment `attempts` and write a `job_logs` error row.
- If the error is retryable **and** `attempts < max_attempts`: schedule a retry with
  **exponential backoff**:
  - Attempt 1 → immediate (≈0s)
  - Attempt 2 → ~30s
  - Attempt 3 → ~2m
  - General: `delay = base * factor^(attempts-1)` (configurable), optional jitter, capped.
  - Job status returns to `pending`; id placed in `jobs:scheduled` at `now + delay`.
- If the error is non-retryable, or `attempts == max_attempts`: set status `failed`,
  persist `error`. Terminal until a manual `POST /jobs/{id}/retry`.
- **Manual retry** resets `attempts` to 0 and clears `error`/`result`, giving the job a
  full fresh budget — a human retry usually follows a fix, so continuing from an
  exhausted counter would fail immediately. `job_logs` keeps the full history across
  retries, so nothing is actually lost by clearing the current error.

## 5.4 Logging  *(NFR-6 … NFR-6c)*

One JSON object per line (`LOG_FORMAT=json`), or a readable form with the same
fields appended for local work (`text`). Base fields are `ts` (explicit UTC, `…Z`),
`level`, `logger`, `msg`; anything passed via `extra` is promoted to a top-level field.

**Ambient context.** Job and request identity are attached by a `ContextVar` rather
than threaded through every call site, so a handler's own log lines inherit the job
they belong to without knowing about logging:

```json
{"ts":"2026-08-03T10:47:17.601Z","level":"INFO","logger":"ejobby.worker",
 "msg":"job completed","job_id":"5737127e-…","runner":"runner-2","priority":6,
 "job_type":"email","attempt":1,"max_attempts":3}
```

Identity used to live inside the message (`"[runner-2] job abc… completed"`), which
reads fine and cannot be filtered on. It is now queryable: `job_id=…` returns that
job's whole lifecycle across runners and retries.

**Why `ContextVar` and not a thread-local.** A worker runs `WORKER_CONCURRENCY` jobs
concurrently as asyncio tasks *in one thread*. A thread-local would be shared by all
of them, so lines would be attributed to whichever job set the value last — worse
than no context, because it looks authoritative. `ContextVar` copies per task. There
is a test that interleaves three jobs and asserts no bleed.

**Requests.** Middleware mints or honours `X-Request-ID`, binds it for the duration,
echoes it back, and logs one `request` line with status and duration. uvicorn's own
access log is silenced — it duplicated that line without the structure.

Distinct from the `job_logs` table, which is user-facing per-job history surfaced in
the UI. These are operator logs.

## 6. Configuration

| Key | Default | Description |
|-----|---------|-------------|
| `DATABASE_URL` | — | Postgres DSN |
| `REDIS_URL` | — | Redis connection URL |
| `JWT_SECRET` | — | Signing secret for tokens |
| `JWT_EXPIRES_IN` | `3600` | Token lifetime (seconds) |
| `WORKER_CONCURRENCY` | `4` | Concurrent jobs per worker process |
| `JOB_TIMEOUT` | `300` | Per-job execution timeout (seconds) |
| `LEASE_TIMEOUT` | `600` | Visibility timeout before a job is reclaimed |
| `LOG_LEVEL` | `INFO` | Root log level |
| `LOG_FORMAT` | `json` | `json` for shipping, `text` for local reading |
| `RECONCILE_INTERVAL` | `60` | Seconds between checks for Postgres jobs missing from Redis |
| `RECONCILE_BATCH` | `1000` | Max jobs re-enqueued per reconcile pass |
| `DB_POOL_SIZE` | `10` | SQLAlchemy pool; must clear 2 × `WORKER_CONCURRENCY` |
| `DB_MAX_OVERFLOW` | `20` | Burst connections above the pool |
| `RETRY_BASE_DELAY` | `30` | Backoff base (seconds) |
| `RETRY_FACTOR` | `4` | Backoff growth factor |
| `DEFAULT_MAX_ATTEMPTS` | `3` | Default attempts cap |
| `WEBHOOK_FAILURE_RATE` | `0.2` | Simulated failure rate for the `webhook` job type (set `0`/`1` in tests) |
| `PROGRESS_UPDATE_INTERVAL` | `1` | Min seconds between `progress` writes for batch jobs |
| `NEXT_PUBLIC_API_URL` | `http://localhost:8000` | API base URL used by the web app |
| `NEXT_PUBLIC_POLL_INTERVAL_MS` | `5000` | Dashboard refresh interval |

## 7. Testing strategy

- **Unit:** handler registry, backoff calculation, state-transition guards (cancel/retry
  legality), Redis queue scoring, batch progress arithmetic.
- **Integration:** API + Postgres + Redis via docker-compose — submit → worker executes
  → completed; failure → backoff → failed; cancel; scheduled promotion; idempotency dedup.
- **Job types:** `email`/`report` complete with the expected result shape; `webhook` at
  `WEBHOOK_FAILURE_RATE=1` exhausts `max_attempts` and lands in `failed` with the backoff
  delays observed; at `0` it completes first try; `batch` drives `progress` 0→100 and
  returns a summary matching the item count.
- **Recovery:** kill a worker mid-job, assert lease reclaim re-runs the job.
- **Web:** dashboard renders cards/charts from a mocked `GET /stats`; action buttons are
  enabled/disabled correctly for each status (the FR-23 matrix); creation modal validates
  and posts the right body per job type; a `401` mid-poll redirects to login.

## 8. Sequence / edge cases

- **Duplicate submit** (same idempotency key, concurrent) — unique constraint +
  upsert/return-existing; only one job created.
- **Cancel racing with claim** — cancel only succeeds while `pending`/`scheduled`; a
  worker that claims first wins and the cancel returns `409`.
- **Worker crash mid-job** — lease expires → scheduler reclaims → re-run (at-least-once;
  handler idempotency expected).
- **Clock/scheduling** — scheduled jobs never run before `scheduled_at`; scheduler tick
  interval bounds promotion latency.
- **Poison job** — repeatedly fails to `max_attempts` → terminal `failed` with error
  captured; no infinite loop.
- **Progress write amplification** — a large `batch` would issue one UPDATE per item;
  writes are throttled to at most one per `PROGRESS_UPDATE_INTERVAL` (and on completion),
  so progress is approximate between ticks.
- **Batch retry restarts from item 0** — no per-item checkpoint in v1, so already-
  processed items are reprocessed on retry. Acceptable only because handlers are
  required to be idempotent.
- **Long job vs. lease** — `report` (3–5s) is far under `LEASE_TIMEOUT`, but a large
  `batch` can exceed it; the worker must heartbeat-extend its lease or the job will be
  reclaimed and run concurrently with itself.
- **Stale UI row** — a job's status can change between a poll and a click, so an action
  the UI showed as enabled may return `409`. The UI treats `409` as "you were looking at
  stale data": toast + refetch, never a hard error.
- **Polling under load** — every open dashboard issues two requests per interval. The
  `/stats` aggregate queries must stay index-backed, and polling pauses on hidden tabs
  so idle browsers do not accumulate load.
