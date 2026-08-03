"""Simulated webhook call: sleep 1-2s, fail ~20% of the time.

The failure is deliberate — it exercises the retry/backoff path. Tests pin
WEBHOOK_FAILURE_RATE to 0 or 1 to make the outcome deterministic.
"""

from __future__ import annotations

import asyncio
import random
from typing import Any, Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field

from backend.config import settings
from backend.handlers.base import JobContext, NonRetryableError, WebhookError, register
from backend.models import LogLevel


class WebhookPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # AnyHttpUrl pins the scheme to http/https. Without it a payload could name
    # file:// or gopher:// and a real HTTP client would happily follow it — the
    # cheapest half of SSRF defence.
    url: AnyHttpUrl
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    body: dict[str, Any] = Field(default_factory=dict)


@register("webhook", WebhookPayload)
async def call_webhook(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    url = payload.get("url")
    if not url:
        raise NonRetryableError("webhook job requires a 'url' field")

    method = payload.get("method", "POST")
    await ctx.log(LogLevel.INFO, f"Calling {method} {url}")
    await asyncio.sleep(random.uniform(1.0, 2.0))

    if random.random() < settings.webhook_failure_rate:
        await ctx.log(LogLevel.WARNING, f"Webhook returned 503 (attempt {ctx.attempt})")
        raise WebhookError(f"webhook {url} returned 503 Service Unavailable")

    return {"status_code": 200, "url": url, "method": method}
