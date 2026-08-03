# ejobby

> A distributed background job processing system. Clients submit jobs over an HTTP
> API; jobs are queued in Redis, executed by worker processes, and their state and
> results are persisted in Postgres.

## 1. How to run the project

**Prerequisites**
- Docker + Docker Compose
- (For local dev outside containers) Python 3.12, Node.js 20+

**Setup**
```bash
cp .env.example .env        # configure DB / Redis / JWT secret
```

**Run (everything: API, workers, web, Postgres, Redis)**
```bash
docker compose up --build
```

- Web UI: http://localhost:3000 — sign in with `demo` / `demo`
- API: http://localhost:8000 (OpenAPI docs at `/docs`)
- Postgres is published on host port **5433** (not 5432, to avoid colliding with a
  local install); override with `POSTGRES_PORT`. Redis is on 6379 (`REDIS_PORT`).

Scale workers with `docker compose up -d --scale worker=3`.

### What's implemented

This build covers the core flow — **submit → queue → process → complete** — plus the
retry path and crash recovery:

| Working                                                                                 | Not built yet |
|-----------------------------------------------------------------------------------------|---------------|
| `POST /auth/token`, `POST /jobs`, `GET /jobs`, `GET /jobs/{id}`, `GET /health`          | A real users table (v1 uses a seeded demo user) |
| `POST /jobs/{id}/cancel`, `POST /jobs/{id}/retry`, `GET /jobs/{id}/logs`, `GET /stats`  | Web UI tests (no `test` script yet) |
| All four job types, priority ordering, progress reporting                               |End-to-end API integration tests |
| Retryable vs non-retryable errors (validation failures fail fast)                       | |
| Crash recovery via lease reclaim + `run_token` fencing; idempotency keys                | |
| Reconciler: rebuilds the Redis queue from Postgres after a Redis loss                   | |
| Structured JSON logging with job / request context (`LOG_FORMAT=text` for local)        | |
| `restart: unless-stopped` on all services                                               | |
| Dead-letter triage: bulk retry / archive / unarchive / purge                            | |
| Web UI: login, job list with filters + polling, create-job modal                        | |
| Dashboard stat cards, status donut, type bar chart                                      | |
| Job detail drawer: error, traceback, retry history, per-job log                         | |
| Working cancel/retry buttons with stale-row (409) handling                              | |
| Light/dark theme following the OS preference, with a header toggle                      | |

**Run components individually (local dev)**
```bash
# API
uvicorn backend.main:app --reload --port 8000
# Worker
python -m backend.worker
# Web
cd frontend && npm install && npm run dev
```

## 2. How to run tests

```bash
docker compose run --rm api pytest -q
```

- **Unit** — queue score ordering, backoff timing/jitter, all four job handlers
  (forced-failure and progress paths included), retryable vs non-retryable classification.
- **Concurrency** (`tests/test_concurrency.py`) — runs the races for real against
  Postgres and Redis: N workers claiming one queue, cancel vs claim, concurrent
  idempotent submissions, simultaneous scheduler promotions, double retry, and a
  reclaimed worker attempting to write. These need the compose services, so drop the
  `--no-deps` flag; they use a separate `ejobby_test` database and Redis DB 15.

**Multi-worker check:**
```bash
docker compose up -d --scale worker=3
```
120 jobs across 3 workers (12 slots) drain in ~22s with every job executed exactly
once — no re-runs, no duplicate execution, no leaked fencing tokens.

## 3. How to submit a test job (example request)

First obtain a token, then submit a job:

```bash
# 1. get a JWT
TOKEN=$(curl -s -X POST http://localhost:8000/auth/token \
  -H "Content-Type: application/json" \
  -d '{"username":"demo","password":"demo"}' | jq -r .access_token)

# 2. submit a job
curl -X POST http://localhost:8000/jobs \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "type": "email",
    "payload": { "to": "user@example.com", "subject": "Hi" },
    "priority": 5,
    "max_attempts": 3,
    "idempotency_key": "email-user-123"
  }'
```

**Expected response** (`201 Created`)
```json
{
  "id": "b3f1c2e4-...",
  "type": "email",
  "status": "pending",
  "priority": 5,
  "attempts": 0,
  "max_attempts": 3,
  "created_at": "2026-08-02T10:00:00Z"
}
```

Poll status — after ~1–3s the job reports `completed` with a mock message ID:
```bash
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/jobs/b3f1c2e4-...
```

### Available job types

All four are simulated (they sleep rather than perform real I/O) and exist to exercise
the queue, retry, and progress machinery. Details in [DESIGN.md](docs/DESIGN.md) §3.3.

| Type | Simulates | Duration | Notes |
|------|-----------|----------|-------|
| `email` | Sending an email | 1–3s | Returns a mock message ID |
| `webhook` | Calling an external webhook | 1–2s | **~20% fail on purpose** — use this to watch retries/backoff |
| `report` | Generating a report | 3–5s | Returns a mock file URL |
| `batch` | Processing N items | ~N × delay | Reports `progress` 0→100 as it runs |

**To watch the retry path** (webhook fails ~20% of the time; raise the rate to force it):
```bash
curl -X POST http://localhost:8000/jobs -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"type":"webhook","payload":{"url":"https://example.com/hook"},"max_attempts":3}'
```

**To watch progress reporting:**
```bash
curl -X POST http://localhost:8000/jobs -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"type":"batch","payload":{"items":[1,2,3,4,5],"item_delay_ms":500}}'
```

## 4. Brief architecture overview

The **API service** (FastAPI) accepts submissions and status queries, writes job
state to **Postgres**, and enqueues work in **Redis**. **Worker processes** pull
jobs from Redis, execute them, and update state/results in Postgres. Failed jobs
are retried automatically with exponential backoff; jobs can also be scheduled for
future execution, cancelled, or manually retried.

```
Client ──▶ API ──▶ Queue (Redis)
            │           │
            ▼           ▼
           DB  ◀──── Worker
        (Postgres)  Processes
```

See [ARCHITECTURE.md](docs/ARCHITECTURE.md) for detail.

## Spec documents

All specs live in [`docs/`](docs):

- [REQUIREMENTS.md](docs/REQUIREMENTS.md) — what the system must do
- [ARCHITECTURE.md](docs/ARCHITECTURE.md) — how it is structured
- [DATA_MODEL.md](docs/DATA_MODEL.md) — entities and schemas
- [DESIGN.md](docs/DESIGN.md) — API & component design
- [DECISIONS.md](docs/DECISIONS.md) — design decisions and rationale
- [AI_USAGE.md](docs/AI_USAGE.md) — how AI tooling was used
