"""Simulated report generation: sleep 3-5s, return a mock file URL."""

from __future__ import annotations

import asyncio
import random
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from backend.handlers.base import JobContext, register
from backend.models import LogLevel


class ReportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # This value is interpolated into the returned file_url, so it is constrained
    # to a slug. Unconstrained, a report_type of "../../etc/passwd" or one
    # containing a newline would end up embedded in a URL we hand back to callers.
    report_type: str = Field(
        default="generic", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"
    )
    range: dict[str, Any] = Field(default_factory=dict)


@register("report", ReportPayload)
async def generate_report(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    report_type = payload.get("report_type", "generic")

    await ctx.log(LogLevel.INFO, f"Generating {report_type} report")
    await asyncio.sleep(random.uniform(3.0, 5.0))

    report_id = uuid.uuid4().hex
    return {
        "file_url": f"https://reports.example.com/{report_type}/{report_id}.pdf",
        "report_type": report_type,
        "rows": random.randint(100, 10_000),
    }
