"""Structured logging with ambient job/request context.

Every line carries the identity of the work that produced it, so logs can be
filtered by `job_id` or `request_id` instead of grepped. Job identity used to be
interpolated into message strings (`"[runner-2] job abc… completed"`), which
reads fine and queries terribly.

Context is held in a `ContextVar`, **not** a thread-local. The worker runs
`WORKER_CONCURRENCY` jobs concurrently as asyncio tasks in a single thread, so a
thread-local would be shared between them and lines would be attributed to the
wrong job. Each asyncio task gets its own copy of a ContextVar, which is exactly
the isolation needed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterator, TextIO

_context: ContextVar[dict[str, Any]] = ContextVar("log_context", default={})

# Anything already on a LogRecord; everything else passed via `extra` is treated
# as a structured field.
_RESERVED = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__
) | {"message", "asctime", "taskName"}


@contextlib.contextmanager
def log_context(**fields: Any) -> Iterator[None]:
    """Attach fields to every log line emitted inside this block.

    Nests: an inner block adds to the outer one rather than replacing it, and the
    previous state is restored on exit even if the body raises.
    """
    token = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def current_context() -> dict[str, Any]:
    return dict(_context.get())


def _timestamp(created: float) -> str:
    return (
        datetime.fromtimestamp(created, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with context and `extra` fields merged in."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _timestamp(record.created),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        payload.update(_context.get())

        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value

        if record.exc_info:
            payload["error"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)

        # default=str so a UUID or datetime field never breaks a log line.
        return json.dumps(payload, default=str)


class TextFormatter(logging.Formatter):
    """Human-readable form for local work; same fields, appended compactly."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
            datefmt="%H:%M:%S",
        )

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        fields = {
            **_context.get(),
            **{
                k: v
                for k, v in record.__dict__.items()
                if k not in _RESERVED and not k.startswith("_")
            },
        }
        if not fields:
            return base
        rendered = " ".join(f"{k}={v}" for k, v in fields.items())
        return f"{base}  [{rendered}]"


def build_formatter(fmt: str) -> logging.Formatter:
    return JsonFormatter() if fmt == "json" else TextFormatter()


def configure_logging(
    level: str = "INFO", fmt: str = "json", stream: TextIO | None = None
) -> logging.Handler:
    """Install a single root handler. Idempotent — safe to call more than once."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(build_formatter(fmt))

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())

    # uvicorn installs its own handlers; strip them so its lines come out in our
    # format instead of a second one.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True

    # Silence uvicorn's access log: the request middleware already emits the same
    # request with a request_id, status and duration as real fields, so keeping
    # both means every request is logged twice, once unstructured.
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False

    return handler
