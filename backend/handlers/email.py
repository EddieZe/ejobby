"""Simulated email send: sleep 1-3s, return a mock message ID."""

from __future__ import annotations

import asyncio
import random
import uuid
from typing import Any

from backend.handlers.base import JobContext, NonRetryableError, register
from backend.models import LogLevel


@register("email")
async def send_email(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    recipient = payload.get("to")
    if not recipient:
        # Non-retryable: the payload will not grow a 'to' field on the next attempt.
        raise NonRetryableError("email job requires a 'to' field")

    await ctx.log(LogLevel.INFO, f"Sending email to {recipient}")
    await asyncio.sleep(random.uniform(1.0, 3.0))

    return {
        "message_id": f"msg_{uuid.uuid4().hex[:12]}",
        "to": recipient,
        "subject": payload.get("subject"),
    }
