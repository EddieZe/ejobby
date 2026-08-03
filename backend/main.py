import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from backend.api import auth, health, jobs, stats
from backend.config import settings
from backend.logging_config import configure_logging, log_context
from backend.queue import JobQueue

configure_logging(settings.log_level, settings.log_format)
logger = logging.getLogger("ejobby.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.queue = JobQueue.from_url()
    try:
        yield
    finally:
        await app.state.queue.close()


app = FastAPI(
    title="ejobby",
    description="Distributed background job processing system",
    version="0.1.0",
    lifespan=lifespan,
)

# The web app is served from a different origin in development.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def request_context(request: Request, call_next):
    """Tag every line produced while serving a request.

    An inbound `X-Request-ID` is honoured so a caller's correlation id flows into
    our logs; otherwise one is minted and echoed back in the response.
    """
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]

    with log_context(
        request_id=request_id, method=request.method, path=request.url.path
    ):
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "request failed",
                extra={"duration_ms": round((time.perf_counter() - started) * 1000, 1)},
            )
            raise

        response.headers["x-request-id"] = request_id
        logger.info(
            "request",
            extra={
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )
        return response


app.include_router(health.router)
app.include_router(auth.router)
app.include_router(jobs.router)
app.include_router(stats.router)
