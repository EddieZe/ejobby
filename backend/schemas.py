from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.config import settings
from backend.models import MAX_PRIORITY, MIN_PRIORITY


class TokenRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class JobCreate(BaseModel):
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=0, ge=MIN_PRIORITY, le=MAX_PRIORITY)
    max_attempts: int = Field(default=settings.default_max_attempts, ge=1, le=20)
    scheduled_at: datetime | None = Field(
        default=None,
        description=(
            "Earliest execution time. Send an explicit offset (…Z or +02:00); a "
            "naive timestamp is interpreted as UTC. Past values run immediately."
        ),
    )
    idempotency_key: str | None = Field(default=None, max_length=255)

    @field_validator("scheduled_at")
    @classmethod
    def _assume_utc_when_naive(cls, value: datetime | None) -> datetime | None:
        """Attach UTC to a naive timestamp instead of blowing up downstream.

        `<input type="datetime-local">` yields no offset, so naive values reach the
        API in normal use. Everything past this point compares against an
        offset-aware "now", and mixing the two raises TypeError — which surfaced
        as a 500 rather than a validation error.
        """
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class DeadLetterCounts(BaseModel):
    total: int
    unarchived: int


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: str
    payload: dict[str, Any]
    status: str
    priority: int
    attempts: int
    max_attempts: int
    progress: int
    error: dict[str, Any] | None
    result: dict[str, Any] | None
    scheduled_at: datetime | None
    idempotency_key: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    archived_at: datetime | None


class JobList(BaseModel):
    items: list[JobOut]
    total: int
    limit: int
    offset: int


class BulkRequest(BaseModel):
    """Target either an explicit selection or everything matching a filter.

    `ids` wins when present. Both are always scoped to failed jobs server-side —
    a bulk call can never reach a live job.
    """

    ids: list[uuid.UUID] | None = None
    type: str | None = None
    archived: bool | None = None


class BulkResult(BaseModel):
    affected: int
    capped: bool = Field(
        default=False,
        description="True if the batch limit was hit and more rows still match.",
    )


class JobLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    level: str
    message: str
    meta: dict[str, Any] | None
    created_at: datetime


class JobLogList(BaseModel):
    items: list[JobLogOut]


class StatsResponse(BaseModel):
    total: int
    by_status: dict[str, int]
    by_type: dict[str, int]
    dead_letters: "DeadLetterCounts"
    watermark: datetime | None = Field(
        default=None,
        description=(
            "Most recent write to any job. With `total`, lets a client tell "
            "whether the job list is worth re-fetching."
        ),
    )


class QueueStats(BaseModel):
    pending: int
    scheduled: int
    processing: int
    failed: int


class WorkerInstance(BaseModel):
    id: str
    pid: int | None = None
    hostname: str | None = None
    concurrency: int | None = None
    active: int | None = None
    started_at: datetime | None = None
    last_seen_age_s: float


class WorkersStatus(BaseModel):
    count: int = Field(description="Workers that have reported in recently.")
    capacity: int = Field(description="Total runner slots across those workers.")
    active: int = Field(description="Slots currently executing a job.")
    stalled: bool = Field(
        description=(
            "Work is queued but no worker is alive to take it — the one case "
            "queue depth alone cannot distinguish from a healthy backlog."
        )
    )
    instances: list[WorkerInstance]


class HealthResponse(BaseModel):
    status: str
    db: str
    redis: str
    queue: QueueStats
    workers: WorkersStatus
