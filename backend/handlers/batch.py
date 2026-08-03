"""Simulated batch processing: work through items, reporting progress as it goes.

On retry this restarts from item 0 — there is no per-item checkpoint in v1, so
item processing must be idempotent.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from backend.handlers.base import JobContext, NonRetryableError, register
from backend.models import LogLevel

# Every item is echoed into the stored result, so an unbounded list is both a
# long-running job nobody can cancel and an unbounded row. Capped at submit.
MAX_BATCH_ITEMS = 10_000


class BatchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[Any] = Field(min_length=0, max_length=MAX_BATCH_ITEMS)
    # A per-item delay is a runtime multiplier: 10k items x 60s would pin a worker
    # slot for a week, so the upper bound matters as much as the item count.
    item_delay_ms: int = Field(default=200, ge=0, le=60_000)


@register("batch", BatchPayload)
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
