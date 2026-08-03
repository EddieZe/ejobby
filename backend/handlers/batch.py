"""Simulated batch processing: work through items, reporting progress as it goes.

On retry this restarts from item 0 — there is no per-item checkpoint in v1, so
item processing must be idempotent.
"""

from __future__ import annotations

import asyncio
from typing import Any

from backend.handlers.base import JobContext, NonRetryableError, register
from backend.models import LogLevel


@register("batch")
async def process_batch(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    items = payload.get("items")
    if not isinstance(items, list):
        raise NonRetryableError("batch job requires an 'items' array")
    if not items:
        return {"total": 0, "succeeded": 0, "failed": 0, "results": []}

    delay = max(0, int(payload.get("item_delay_ms", 200))) / 1000
    total = len(items)
    results: list[dict[str, Any]] = []
    succeeded = 0

    await ctx.log(LogLevel.INFO, f"Processing {total} items")

    for index, item in enumerate(items, start=1):
        await asyncio.sleep(delay)
        results.append({"index": index - 1, "item": item, "status": "ok"})
        succeeded += 1
        # Progress writes are throttled downstream, so calling this per item is cheap.
        await ctx.report_progress(index * 100 // total)

    return {
        "total": total,
        "succeeded": succeeded,
        "failed": total - succeeded,
        "results": results,
    }
