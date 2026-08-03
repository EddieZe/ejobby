"""Job type registry.

Importing this package registers every handler. Adding a job type means adding a
module here and importing it below — no schema migration.
"""

from backend.handlers import batch, email, report, webhook  # noqa: F401
from backend.handlers.base import (
    Handler,
    JobContext,
    JobError,
    NonRetryableError,
    WebhookError,
    get_handler,
    get_payload_model,
    known_types,
    register,
)

__all__ = [
    "get_payload_model",
    "Handler",
    "JobContext",
    "JobError",
    "NonRetryableError",
    "WebhookError",
    "get_handler",
    "known_types",
    "register",
]
