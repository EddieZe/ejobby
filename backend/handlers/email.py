"""Simulated email send: sleep 1-3s, return a mock message ID."""

from __future__ import annotations

import asyncio
import random
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from backend.handlers.base import JobContext, NonRetryableError, register
from backend.models import LogLevel


class EmailPayload(BaseModel):
    # extra="forbid" so a typo like "recipient" is a 422 at submit rather than a
    # job that silently does nothing useful, and so unknown keys cannot be used
    # to smuggle unbounded data into a stored row.
    model_config = ConfigDict(extra="forbid")

    to: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    subject: str = Field(default="", max_length=1_000)
    body: str = Field(default="", max_length=100_000)


@register("email", EmailPayload)
async def send_email(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    recipient = payload.get("to")
    if not recipient:
        # Belt and braces: the API validates this, but a handler must not assume
        # its only caller is the API (reconciler re-queues, direct service use).
        raise NonRetryableError("email job requires a 'to' field")

    await ctx.log(LogLevel.INFO, f"Sending email to {recipient}")
    await asyncio.sleep(random.uniform(1.0, 3.0))

    return {
        "message_id": f"msg_{uuid.uuid4().hex[:12]}",
        "to": recipient,
        "subject": payload.get("subject"),
    }
