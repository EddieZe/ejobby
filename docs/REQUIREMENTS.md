# Requirements

> The **what** and **why**. Each requirement is testable and traceable to a design
> element ([DESIGN.md](DESIGN.md)) and an acceptance test.

## 1. Overview

ejobby is a distributed background job processing system. It lets clients submit
units of work ("jobs") via an HTTP API and have them executed asynchronously by a
pool of worker processes. Jobs can be prioritized, scheduled for future execution,
retried automatically on failure, cancelled, and inspected for status/results.

## 2. Goals & Non-Goals

**Goals**
- G1 — Accept job submissions and return status/results via a REST API.
- G2 — Execute jobs reliably and asynchronously, decoupled from the API.
- G3 — Survive worker crashes without losing or silently dropping jobs.
- G4 — Support priority, scheduled execution, and automatic + manual retries.
- G5 — Scale horizontally by adding worker processes.

**Non-Goals**
- NG1 — A visual workflow/DAG builder or job dependencies (each job is independent).
- NG2 — Multi-tenant billing/quotas.
- NG3 — Exactly-once execution (target is at-least-once with idempotency keys).

## 3. Actors / Users

- **API client** — submits, queries, cancels, and retries jobs (authenticated via JWT).
- **Worker process** — pulls and executes jobs; reports progress and results.
- **Scheduler** — promotes scheduled/backoff jobs to the pending queue when due.
- **Operator** — monitors health and queue statistics.

## 4. Functional Requirements

| ID | Requirement | Priority | Acceptance criteria |
|----|-------------|----------|---------------------|
| FR-1 | The API SHALL accept a new job submission (`POST /jobs`) with type, payload, optional priority, max_attempts, scheduled time, and idempotency key. | Must | Valid request returns `201` with a job id and `pending`/`scheduled` status. |
| FR-2 | The API SHALL return a job's status, result, or error by id (`GET /jobs/{id}`). | Must | Returns current status; `result` present when completed, `error` present when failed; `404` if unknown. |
| FR-3 | The API SHALL list jobs with filters for status and type, paginated (`GET /jobs`). | Must | Filtered results match query; pagination metadata returned. |
| FR-4 | The API SHALL cancel a job that is `pending` or `scheduled` (`POST /jobs/{id}/cancel`). | Must | Job transitions to `cancelled`; jobs in `processing`/terminal states return a conflict. |
| FR-5 | The API SHALL retry a `failed` job (`POST /jobs/{id}/retry`). | Must | Job is re-queued to `pending`, attempt counter reset per policy; non-failed jobs rejected. |
| FR-6 | The API SHALL expose a health check with queue statistics (`GET /health`). | Must | Returns service liveness plus pending/scheduled/processing counts. |
| FR-7 | Workers SHALL execute jobs in priority order (higher priority first). | Must | Given mixed priorities, higher-priority ready jobs are dequeued first. |
| FR-8 | The system SHALL execute scheduled jobs no earlier than their scheduled time. | Must | A job with `scheduled_at` in the future is held as `scheduled`, never enters the ready set, and is not claimable until due. |
| FR-8a | A job scheduled for a past time SHALL run immediately rather than never. | Must | Submitting a past `scheduled_at` yields `pending`, not `scheduled`. |
| FR-8b | `scheduled_at` SHALL accept an explicit UTC offset; a naive timestamp SHALL be interpreted as UTC rather than rejected or erroring. | Must | Both `…Z` and offsetless forms are accepted; neither returns a 5xx. |
| FR-8c | The UI SHALL let a submitter choose a future execution time, defaulting to run-now. | Should | The create modal has an off-by-default "Run later" toggle with a datetime picker clamped to the future. |
| FR-9 | Failed jobs SHALL retry automatically with exponential backoff up to max_attempts, then be marked `failed` permanently. | Must | Attempt N is delayed per the backoff schedule; after max_attempts the job stays `failed`. |
| FR-9a | The system SHALL distinguish retryable from non-retryable failures and SHALL NOT retry the latter. | Must | A validation failure (bad/missing payload field) goes straight to `failed` after one attempt; a remote/timeout failure consumes the full retry schedule. |
| FR-9b | Stored errors SHALL record the error type, message, the attempt that produced them, and whether the failure was retryable. | Should | `GET /jobs/{id}` returns an `error` object carrying all four fields. |
| FR-10 | The system SHALL deduplicate submissions sharing an idempotency key. | Should | A repeat submission with the same key returns the existing job, not a new one. |
| FR-11 | Workers SHALL report progress percentage for long-running/batch jobs. | Should | `GET /jobs/{id}` reflects updated `progress` while `processing`. |
| FR-12 | The system SHALL record per-job logs (level, message, metadata, timestamp). | Should | Logs for a job are retrievable and ordered by time. |
| FR-13 | All API endpoints (except health and token issuance) SHALL require a valid JWT. | Must | Missing/invalid token returns `401`. |
| FR-14 | The system SHALL provide an **email** job type that simulates sending an email. | Must | Sleeps 1–3s, completes with a mock message ID in `result`. |
| FR-15 | The system SHALL provide a **webhook** job type that simulates calling an external webhook, failing ~20% of the time. | Must | Sleeps 1–2s; ~80% complete, ~20% raise and enter the retry path. |
| FR-16 | The system SHALL provide a **report** job type that simulates report generation. | Must | Sleeps 3–5s, completes with a mock file URL in `result`. |
| FR-17 | The system SHALL provide a **batch** job type that processes multiple items and reports progress. | Must | Processes each item with a delay, updates `progress` 0→100, returns a summary. |
| FR-18 | The API SHALL expose aggregate job statistics grouped by status and by type (`GET /stats`). | Must | Returns counts per status and per type for the dashboard cards and charts. |
| FR-19a | The system SHALL provide a dead-letter view of permanently failed jobs, split into untriaged and archived. | Should | `GET /jobs?status=failed&archived=false\|true` returns each set; `GET /stats` reports both counts. |
| FR-19b | Operators SHALL be able to bulk retry, bulk archive, and bulk unarchive dead letters, by explicit selection or by filter. | Should | Each returns the number of rows affected; only jobs that were `failed` at write time are touched. |
| FR-19c | Archiving SHALL be reversible and SHALL NOT destroy error history. | Should | Unarchive restores the job to the review queue; `job_logs` is untouched throughout. |
| FR-19d | Purging SHALL permanently delete only dead letters that are already archived. | Should | A purge naming untriaged or non-failed jobs deletes nothing and reports `affected: 0`. |
| FR-19e | Bulk writes SHALL be bounded per request. | Should | At most `BULK_LIMIT` rows per call; the response flags when more still match. |

### 4.1 Web UI

| ID | Requirement | Priority | Acceptance criteria |
|----|-------------|----------|---------------------|
| FR-19 | The Dashboard SHALL be the default screen after login and SHALL be reachable from a `Dashboard` nav link. | Must | Post-login redirect lands on the dashboard; nav link returns to it from any screen. |
| FR-20 | The Dashboard top row SHALL show stat cards: total jobs, pending, processing, completed, failed. | Must | Each card shows a current count matching `GET /stats`. |
| FR-21 | The Dashboard second row SHALL show a donut chart of jobs by status and a bar chart of jobs by type. | Must | Chart segments/bars match the counts from `GET /stats`; each has a legend and empty state. |
| FR-22 | The Dashboard third row SHALL show a scrollable job list with per-job actions. | Must | List scrolls independently; each row exposes Retry, Cancel, and View. |
| FR-23 | Per-job actions SHALL be enabled only when legal for that job's status: Retry only when `failed`, Cancel only when `pending`/`scheduled`. | Must | Buttons render disabled otherwise; a disabled action is never dispatched. |
| FR-24 | The UI SHALL provide a job-creation modal with the client-settable fields from the data model. | Must | Submitting creates a job via `POST /jobs`; validation errors surface inline; the list/stats refresh on success. |
| FR-25 | The Dashboard SHALL reflect job state changes without a manual page reload. | Should | Counts, charts, and list refresh on an interval; in-flight `progress` advances visibly for batch jobs. |
| FR-26 | Unauthenticated users SHALL be redirected to login, and an expired token SHALL not leave the UI in a broken state. | Must | No-token access redirects; a `401` during polling redirects to login rather than erroring silently. |
| FR-27 | The UI SHALL support a light and a dark theme, defaulting to the operating system preference. | Should | Every screen is legible in both themes; no element keeps a hardcoded light background. |
| FR-28 | The dashboard header SHALL expose a theme toggle in its top-right corner, and the choice SHALL persist across reloads. | Should | Clicking switches theme immediately; after reload the chosen theme is still applied, with no flash of the wrong theme during load. |

## 5. Non-Functional Requirements

| ID | Category | Requirement | Target |
|----|----------|-------------|--------|
| NFR-1 | Performance | Job submission latency (API accept → queued). | p95 < 100 ms |
| NFR-2 | Throughput | Sustained job execution across the worker pool. | Scales ~linearly with worker count |
| NFR-3 | Reliability | No job lost on worker crash. | In-flight jobs recovered via lease/visibility timeout |
| NFR-4 | Delivery | Execution semantics. | At-least-once; idempotency keys guard duplicates |
| NFR-4a | Correctness | Concurrent workers SHALL never both execute or both write to the same job. | Atomic claim + status guards + `run_token` fencing; proven by `tests/test_concurrency.py` |
| NFR-4b | Correctness | A worker that loses its lease SHALL NOT write to a job that has been reclaimed. | Its fenced writes match zero rows and are discarded |
| NFR-5 | Availability | API availability. | Stateless API, horizontally scalable |
| NFR-6 | Observability | Logs SHALL be machine-parseable, one JSON object per line. | `LOG_FORMAT=json` (default); `text` for local work |
| NFR-6a | Observability | Every log line produced while running a job SHALL carry that job's identity as fields, not as interpolated message text. | `job_id`, `job_type`, `attempt`, `max_attempts`, `runner`, `priority` present on worker lines |
| NFR-6b | Observability | Every log line produced while serving a request SHALL carry a request id, echoed to the client. | `request_id`, `method`, `path`, `status`, `duration_ms`; `X-Request-ID` honoured inbound and returned |
| NFR-6c | Correctness | Log context SHALL NOT leak between concurrently running jobs. | Held in a `ContextVar`, so each asyncio task keeps its own; covered by test |
| NFR-7 | Security | Auth on all mutating/read endpoints. | JWT bearer tokens |
| NFR-8 | Portability | One-command local bring-up. | `docker-compose up` runs API + workers + deps |

## 6. Constraints & Assumptions

- **Backend:** Python 3.12; **API framework:** FastAPI.
- **Workers:** custom Redis consumer (no Celery/RQ).
- **Queue:** Redis. **Database:** Postgres.
- **Frontend:** Next.js + React + Chakra UI.
- **Deployment:** Docker Compose runs API and workers together.
- Assumption: job handlers are registered in code by `type`; adding a job type is a code change.
- v1 ships four simulated job types (`email`, `webhook`, `report`, `batch`) — they sleep
  rather than perform real I/O, and exist to exercise the queue, retry, and progress
  machinery. See [DESIGN.md](DESIGN.md) §3.3.
- Assumption: a user/identity source exists for JWT issuance (see Open Questions).

## 7. Out of Scope

- Cross-job dependencies / DAGs.
- Auto-scaling infrastructure (manual worker scaling only).
- Long-term result archival / data warehouse export.
- User management

## 8. Open Questions

- [ ] JWT identities: local user table, or external IdP (OAuth provider)? Affects DATA_MODEL.
- [ ] Result size limits — inline JSON in Postgres vs. external blob store for large results?
- [ ] Retention policy for completed jobs and job logs.
