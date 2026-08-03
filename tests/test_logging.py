"""Structured logging: valid JSON, ambient context, and no cross-task bleed.

The last one is the reason this exists as a test rather than an assumption: the
worker runs many jobs concurrently in a single thread, so getting the context
mechanism wrong attributes log lines to the wrong job — which is worse than no
context at all, because it looks authoritative.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import uuid

import pytest

from backend.logging_config import (
    JsonFormatter,
    TextFormatter,
    current_context,
    log_context,
)


@pytest.fixture
def capture():
    """A logger writing JSON lines to a buffer, isolated from global config."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())

    logger = logging.getLogger(f"test.{uuid.uuid4().hex}")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False

    def lines() -> list[dict]:
        return [json.loads(line) for line in stream.getvalue().splitlines() if line]

    return logger, lines


def test_every_line_is_valid_json_with_the_base_fields(capture):
    logger, lines = capture
    logger.info("hello")

    (entry,) = lines()
    assert entry["msg"] == "hello"
    assert entry["level"] == "INFO"
    assert entry["logger"] == logger.name
    assert entry["ts"].endswith("Z"), "timestamp should be explicit UTC"


def test_context_fields_are_attached(capture):
    logger, lines = capture
    with log_context(job_id="abc", job_type="email"):
        logger.info("job started")

    (entry,) = lines()
    assert entry["job_id"] == "abc"
    assert entry["job_type"] == "email"


def test_context_does_not_leak_after_the_block(capture):
    logger, lines = capture
    with log_context(job_id="abc"):
        logger.info("inside")
    logger.info("outside")

    inside, outside = lines()
    assert inside["job_id"] == "abc"
    assert "job_id" not in outside
    assert current_context() == {}


def test_nested_contexts_merge_and_unwind(capture):
    logger, lines = capture
    with log_context(job_id="abc"):
        with log_context(attempt=2):
            logger.info("both")
        logger.info("outer only")

    both, outer = lines()
    assert both == {**both, "job_id": "abc", "attempt": 2}
    assert outer["job_id"] == "abc"
    assert "attempt" not in outer


def test_context_is_restored_when_the_body_raises(capture):
    logger, _ = capture
    with pytest.raises(ValueError):
        with log_context(job_id="abc"):
            raise ValueError("boom")
    assert current_context() == {}


def test_extra_fields_are_promoted_to_top_level(capture):
    logger, lines = capture
    logger.warning("job failed, retrying", extra={"retry_in_s": 30.0})

    (entry,) = lines()
    assert entry["retry_in_s"] == 30.0


def test_exceptions_are_captured_as_a_field(capture):
    logger, lines = capture
    try:
        raise RuntimeError("kaboom")
    except RuntimeError:
        logger.exception("handler blew up")

    (entry,) = lines()
    assert "kaboom" in entry["error"]
    assert "Traceback" in entry["error"]


def test_unserialisable_values_do_not_break_a_line(capture):
    logger, lines = capture
    with log_context(job_id=uuid.uuid4()):
        logger.info("uuid in context")

    (entry,) = lines()  # would raise if json.dumps had failed
    assert isinstance(entry["job_id"], str)


async def test_concurrent_tasks_do_not_share_context(capture):
    """The one that matters: N runners in one thread, one context var.

    A thread-local here would let these overwrite each other and mis-attribute
    every line. ContextVar copies per task, so each job keeps its own.
    """
    logger, lines = capture

    async def run_job(job_id: str, delay: float) -> None:
        with log_context(job_id=job_id):
            await asyncio.sleep(delay)  # force interleaving
            logger.info("step one")
            await asyncio.sleep(delay)
            logger.info("step two")

    # Staggered so the tasks are provably interleaved, not sequential.
    await asyncio.gather(
        run_job("job-a", 0.01),
        run_job("job-b", 0.015),
        run_job("job-c", 0.005),
    )

    entries = lines()
    assert len(entries) == 6
    for job_id in ("job-a", "job-b", "job-c"):
        mine = [e for e in entries if e["job_id"] == job_id]
        assert [e["msg"] for e in mine] == ["step one", "step two"], (
            f"context bled between tasks for {job_id}"
        )


def test_text_format_keeps_the_fields_readable():
    record = logging.LogRecord(
        "ejobby.worker", logging.INFO, __file__, 1, "job completed", (), None
    )
    with log_context(job_id="abc", attempt=2):
        rendered = TextFormatter().format(record)

    assert "job completed" in rendered
    assert "job_id=abc" in rendered
    assert "attempt=2" in rendered
