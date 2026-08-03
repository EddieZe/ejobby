"""Fixtures for tests that need a real Postgres and Redis.

These run against the compose stack (`docker compose run --rm api pytest`) but use
a separate database and Redis DB index so they never touch dev data.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
import redis.asyncio as redis_lib
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.config import settings
from backend.models import Base, Job, JobStatus
from backend.queue import JobQueue

TEST_DB = "ejobby_test"
TEST_REDIS_DB = 15

_db_created = False


def _swap_db(url: str, name: str) -> str:
    return f"{url.rsplit('/', 1)[0]}/{name}"


@pytest_asyncio.fixture
async def engine():
    global _db_created

    if not _db_created:
        admin = create_async_engine(
            _swap_db(settings.database_url, "postgres"), isolation_level="AUTOCOMMIT"
        )
        try:
            async with admin.connect() as conn:
                exists = await conn.scalar(
                    text("SELECT 1 FROM pg_database WHERE datname = :n"),
                    {"n": TEST_DB},
                )
                if not exists:
                    await conn.execute(text(f'CREATE DATABASE "{TEST_DB}"'))
        except Exception as exc:  # no database available -> skip, don't fail
            pytest.skip(f"Postgres not reachable: {exc}")
        finally:
            await admin.dispose()

        # Rebuild the schema from the models once per run. create_all alone would
        # leave a stale table in place after a column is added, and the failure
        # surfaces as a confusing UndefinedColumnError mid-suite.
        setup = create_async_engine(_swap_db(settings.database_url, TEST_DB))
        async with setup.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        await setup.dispose()
        _db_created = True

    eng = create_async_engine(
        _swap_db(settings.database_url, TEST_DB), pool_size=25, max_overflow=10
    )
    async with eng.begin() as conn:
        await conn.execute(text("TRUNCATE jobs, job_logs RESTART IDENTITY CASCADE"))
    yield eng
    await eng.dispose()


@pytest.fixture
def sessions(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def queue():
    client = redis_lib.from_url(
        _swap_db(settings.redis_url, str(TEST_REDIS_DB)), decode_responses=True
    )
    try:
        await client.ping()
    except Exception as exc:
        pytest.skip(f"Redis not reachable: {exc}")
    await client.flushdb()
    q = JobQueue(client)
    yield q
    await client.flushdb()
    await q.close()


@pytest.fixture
def make_pending_job(sessions):
    """Insert a job already in `pending`, ready to be claimed."""

    async def _make(priority: int = 0, max_attempts: int = 3) -> uuid.UUID:
        job = Job(
            id=uuid.uuid4(),
            type="email",
            payload={"to": "race@example.com"},
            status=JobStatus.PENDING.value,
            priority=priority,
            max_attempts=max_attempts,
        )
        async with sessions() as session:
            session.add(job)
            await session.commit()
        return job.id

    return _make
