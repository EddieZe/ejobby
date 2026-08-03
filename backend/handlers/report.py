"""Simulated report generation: sleep 3-5s, return a mock file URL."""

from __future__ import annotations

import asyncio
import random
import uuid
from typing import Any

from backend.handlers.base import JobContext, register
from backend.models import LogLevel


@register("report")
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
