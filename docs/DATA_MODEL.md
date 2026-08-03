# Data Model

> Entities, fields, relationships, and lifecycle. Source of truth is Postgres.

## 1. Entity overview

```
Job 1───* JobLog
```

A **Job** is the unit of work. Each job may have many **JobLog** entries recording
execution events.

## 2. Entities

### 2.1 Job

| Field | Type | Required | Description | Constraints |
|-------|------|----------|-------------|-------------|
| id | UUID | ✓ | Unique identifier | primary key |
| type | text | ✓ | Handler/job type — see §3 JobType | indexed |
| payload | jsonb | ✓ | Input data for the handler | |
| status | text (enum) | ✓ | See §3 JobStatus | indexed, default `pending` |
| priority | int | ✓ | Higher = more urgent | default `0`, indexed |
| attempts | int | ✓ | Attempts made so far | default `0` |
| max_attempts | int | ✓ | Max attempts before permanent failure | default `3`, ≥ 1 |
| error | jsonb | | Error info for failed/retrying jobs — see §5.1 | null unless failed/retrying |
| progress | int | | Progress percentage for batch jobs | 0–100, default `0` |
| scheduled_at | timestamptz | | Earliest execution time (future scheduling) | null = run ASAP; indexed |
| result | jsonb | | Handler output | null until completed |
| idempotency_key | text | | Dedup key for duplicate prevention | unique (per active window) |
| run_token | uuid | | Fencing token, reissued on each claim; guards every write made during that run | null unless processing |
| archived_at | timestamptz | | Dead-letter triage: set when a failed job has been reviewed and set aside | null unless triaged; cleared on retry |
| created_at | timestamptz | ✓ | Submission time | default now() |
| started_at | timestamptz | | When processing began | null until processing |
| completed_at | timestamptz | | When it reached a terminal state | null until terminal |
| updated_at | timestamptz | ✓ | Last state change | default now(), auto-update |

**Suggested indexes:** `(status)`, `(type)`, `(status, priority DESC)`,
`(scheduled_at)`, unique `(idempotency_key)`.

**Lifecycle / states:** see §3.

### 2.2 JobLog *(optional but recommended)*

| Field | Type | Required | Description | Constraints |
|-------|------|----------|-------------|-------------|
| id | bigserial / UUID | ✓ | Unique identifier | primary key |
| job_id | UUID | ✓ | Owning job | FK → Job.id, indexed |
| level | text (enum) | ✓ | `info` \| `warning` \| `error` | |
| message | text | ✓ | Human-readable log line | |
| metadata | jsonb | | Structured context (attempt no., worker id, …) | |
| created_at | timestamptz | ✓ | Log timestamp | default now(), indexed |

## 3. Enumerations

**JobStatus**

| Value | Meaning | Terminal? |
|-------|---------|-----------|
| `scheduled` | Awaiting a future execution time | no |
| `pending` | Ready (or waiting on backoff) to be picked up | no |
| `processing` | Claimed by a worker and running | no |
| `completed` | Finished successfully; `result` set | yes |
| `failed` | Exhausted `max_attempts`; `error` set | yes* |
| `cancelled` | Cancelled while pending/scheduled | yes |

\* `failed` is terminal until a manual retry re-queues it to `pending`.

**State transitions**

```
                 ┌───────────┐
      ┌──────────│ SCHEDULED │ (future execution)
      │          └─────┬─────┘
      │  (scheduled time arrives)
      ▼                ▼
 ┌─────────┐      ┌────────────┐
 │ PENDING │─────▶│ PROCESSING │
 └────┬────┘      └─────┬──────┘
      │                 │
 (cancel)      ┌────────┼─────────┐
      │        ▼        ▼         ▼
 ┌─────────┐ ┌─────────┐   ┌────────┐
 │CANCELLED│ │COMPLETED│   │ FAILED │
 └─────────┘ └─────────┘   └───┬────┘
                               │ (auto-retry while attempts < max: backoff → PENDING)
                               │ (manual retry from terminal FAILED → PENDING)
                               ▼
                          ┌─────────┐
                          │ PENDING │
                          └─────────┘
```

Notes:
- Auto-retry: on handler failure with `attempts < max_attempts`, the job returns to
  `pending` (delayed via backoff) rather than entering `failed`.
- `failed` is only reached after `attempts == max_attempts`.
- `cancelled` is reachable from `scheduled` and `pending` only, never from `processing`.

**JobType** (v1 — all simulated; see [DESIGN.md](DESIGN.md) §3.3)

| Value | Simulated work | Duration | Reports progress? |
|-------|----------------|----------|-------------------|
| `email` | Sending an email; returns a mock message ID | 1–3s | no |
| `webhook` | Calling an external webhook; ~20% failure to exercise retries | 1–2s | no |
| `report` | Generating a report; returns a mock file URL | 3–5s | no |
| `batch` | Processing N items with a per-item delay; returns a summary | ~N × delay | **yes** (0→100) |

Stored as `text` rather than a Postgres enum — adding a job type should be a code change
(register a handler), not a schema migration. Validity is enforced at submit time against
the handler registry.

**LogLevel:** `info`, `warning`, `error`.

## 4. Persistence

- **Store:** Postgres. `payload`, `result`, `error`, `metadata` as `jsonb`.
- **Key indexes:** listed under §2.1 for the list/filter endpoint and the scheduler scan.
- **Retention / TTL:** TBD — policy for pruning old `completed`/`failed` jobs and logs
  (see REQUIREMENTS Open Questions).
- **Redis (transient, not source of truth):** ready sorted set, scheduled sorted set,
  processing (lease) sorted set — hold job ids/envelopes only.

## 5. Schemas / contracts

### 5.1 `Job.error`

```json
{
  "type": "NonRetryableError",
  "message": "email job requires a 'to' field",
  "traceback": "…truncated to 5 frames…",
  "attempt": 1,
  "retryable": false
}
```

`retryable` records whether the worker considered the failure worth another attempt
(see [DESIGN.md](DESIGN.md) §5.1). It is what distinguishes "gave up after 1 of 3
attempts because retrying is pointless" from "still has attempts left". Cleared on a
manual retry; the full history stays in `job_logs`.


**Job (API representation)**
```json
{
  "id": "uuid",
  "type": "email",
  "payload": { "to": "user@example.com", "subject": "Hi" },
  "status": "pending",
  "priority": 5,
  "attempts": 0,
  "max_attempts": 3,
  "progress": 0,
  "error": null,
  "result": null,
  "scheduled_at": null,
  "idempotency_key": "email-user-123",
  "created_at": "2026-08-02T10:00:00Z",
  "started_at": null,
  "completed_at": null
}
```

## 6. Migrations

- Managed with a migration tool (e.g. Alembic) checked into the repo.
- Enum changes (new statuses/levels) and index additions go through migrations; never
  edit the DB by hand.
