"""Payload and result limits that apply regardless of job type.

Per-type schemas (declared beside each handler) constrain *shape*. These constrain
*size and structure*, which no schema can: a payload that satisfies every field
rule can still be 50 MB of nested lists. They also cover types that declare no
schema at all.
"""

from __future__ import annotations

import json
from typing import Any


class PayloadTooLarge(ValueError):
    """Serialised payload exceeds the configured byte limit."""


class PayloadTooDeep(ValueError):
    """Payload nests deeper than the configured limit."""


def serialised_size(value: Any) -> int:
    """Byte length of the value as it will be stored."""
    return len(json.dumps(value, default=str).encode("utf-8"))


def max_depth(value: Any) -> int:
    """Nesting depth, counting the outermost container as 1.

    Iterative rather than recursive on purpose: measuring the depth of a hostile
    payload must not itself risk a RecursionError.
    """
    deepest = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        deepest = max(deepest, depth)
        if isinstance(current, dict):
            stack.extend((child, depth + 1) for child in current.values())
        elif isinstance(current, (list, tuple)):
            stack.extend((child, depth + 1) for child in current)
    return deepest


def check_payload(payload: Any, *, max_bytes: int, max_nesting: int) -> None:
    """Raise if the payload is too big or too deeply nested."""
    size = serialised_size(payload)
    if size > max_bytes:
        raise PayloadTooLarge(
            f"payload is {size} bytes, limit is {max_bytes}"
        )

    depth = max_depth(payload)
    if depth > max_nesting:
        raise PayloadTooDeep(
            f"payload nests {depth} levels deep, limit is {max_nesting}"
        )
