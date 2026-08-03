import uuid

import pytest

from backend.config import settings
from backend.handlers import (
    JobContext,
    JobError,
    NonRetryableError,
    WebhookError,
    get_handler,
    known_types,
)


def make_ctx(progress: list[int]) -> JobContext:
    async def on_progress(percent: int) -> None:
        progress.append(percent)

    async def on_log(level, message, meta) -> None:
        return None

    return JobContext(
        job_id=uuid.uuid4(), attempt=1, _on_progress=on_progress, _on_log=on_log
    )


def test_all_four_types_registered():
    assert known_types() == ["batch", "email", "report", "webhook"]


async def test_email_returns_message_id():
    result = await get_handler("email")({"to": "a@b.com"}, make_ctx([]))
    assert result["message_id"].startswith("msg_")
    assert result["to"] == "a@b.com"


async def test_email_rejects_missing_recipient():
    # Non-retryable: no amount of waiting adds a 'to' field to the payload.
    with pytest.raises(NonRetryableError):
        await get_handler("email")({}, make_ctx([]))


async def test_webhook_fails_when_rate_is_one(monkeypatch):
    monkeypatch.setattr(settings, "webhook_failure_rate", 1.0)
    with pytest.raises(WebhookError):
        await get_handler("webhook")({"url": "https://x.test"}, make_ctx([]))


async def test_webhook_succeeds_when_rate_is_zero(monkeypatch):
    monkeypatch.setattr(settings, "webhook_failure_rate", 0.0)
    result = await get_handler("webhook")({"url": "https://x.test"}, make_ctx([]))
    assert result["status_code"] == 200


async def test_batch_reports_progress_to_100():
    progress: list[int] = []
    result = await get_handler("batch")(
        {"items": [1, 2, 3, 4], "item_delay_ms": 0}, make_ctx(progress)
    )
    assert result["total"] == 4
    assert result["succeeded"] == 4
    assert progress[-1] == 100
    assert progress == sorted(progress)


async def test_batch_rejects_non_list_items():
    with pytest.raises(NonRetryableError):
        await get_handler("batch")({"items": "nope"}, make_ctx([]))


async def test_webhook_rejects_missing_url():
    with pytest.raises(NonRetryableError):
        await get_handler("webhook")({}, make_ctx([]))


def test_validation_errors_are_not_retryable_but_remote_errors_are():
    # This distinction is what the worker branches on to decide retry vs fail-now.
    assert issubclass(NonRetryableError, JobError)
    assert not issubclass(WebhookError, NonRetryableError)
