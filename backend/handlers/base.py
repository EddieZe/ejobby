from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from backend.models import LogLevel


class JobError(Exception):
    """Raised by a handler to signal a retryable failure."""


class NonRetryableError(JobError):
    """A failure that retrying cannot fix — bad payload, unknown type, rejected input.

    Retrying these only wastes attempts and delays the permanent `failed` state:
    a job missing a required field will still be missing it in two minutes. The
    worker skips straight to `failed` when it sees this.
    """


class WebhookError(JobError):
    """Retryable: the remote end may be healthy on the next attempt."""


@dataclass
class JobContext:
    """Handed to a handler so it can report progress and log without touching the DB."""

    job_id: uuid.UUID
    attempt: int
    _on_progress: Callable[[int], Awaitable[None]]
    _on_log: Callable[[LogLevel, str, dict[str, Any] | None], Awaitable[None]]

    async def report_progress(self, percent: int) -> None:
        await self._on_progress(max(0, min(100, int(percent))))

    async def log(
        self,
        level: LogLevel,
        message: str,
        meta: dict[str, Any] | None = None,
    ) -> None:
        await self._on_log(level, message, meta)


class Handler(Protocol):
    async def __call__(
        self, payload: dict[str, Any], ctx: JobContext
    ) -> dict[str, Any]: ...


_REGISTRY: dict[str, Handler] = {}


def register(job_type: str) -> Callable[[Handler], Handler]:
    def decorator(fn: Handler) -> Handler:
        _REGISTRY[job_type] = fn
        return fn

    return decorator


def get_handler(job_type: str) -> Handler | None:
    return _REGISTRY.get(job_type)


def known_types() -> list[str]:
    return sorted(_REGISTRY)
