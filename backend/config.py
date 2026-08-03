from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # "json" for anything that ships logs; "text" is easier to read locally.
    log_level: str = "INFO"
    log_format: str = "json"

    database_url: str = "postgresql+asyncpg://ejobby:ejobby@localhost:5432/ejobby"
    redis_url: str = "redis://localhost:6379/0"

    # Each runner holds one session for the job and briefly opens a second for
    # progress/log writes, so the pool must clear 2 x WORKER_CONCURRENCY or
    # runners start blocking on each other instead of on their handlers.
    db_pool_size: int = 10
    db_max_overflow: int = 20

    # Auth — v1 authenticates a single seeded demo user (no users table).
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    jwt_expires_in: int = 3600
    demo_user: str = "demo"
    demo_password: str = "demo"

    # Worker
    worker_concurrency: int = 4
    # Liveness publishing for /health. Stale window is deliberately several
    # heartbeats wide so one slow tick does not report a healthy worker as gone.
    worker_heartbeat_interval: float = 5.0
    worker_stale_after: float = 15.0
    job_timeout: int = 300
    lease_timeout: int = 600

    # Retry / backoff
    retry_base_delay: int = 30
    retry_factor: int = 4
    default_max_attempts: int = 3

    # Submission backpressure, per authenticated user. Both windows apply; the
    # tighter one bites first.
    rate_limit_enabled: bool = True
    rate_limit_per_minute: int = 100
    rate_limit_per_hour: int = 1000

    # Payload / result limits. These apply to every job type, including ones that
    # declare no schema, because they bound storage and parser cost rather than
    # shape.
    max_payload_bytes: int = 64 * 1024
    max_payload_depth: int = 10
    max_result_bytes: int = 256 * 1024

    # Job type simulation
    webhook_failure_rate: float = 0.2
    progress_update_interval: float = 1.0

    # Loop tuning
    queue_poll_interval: float = 0.2
    scheduler_tick_interval: float = 1.0
    # How often to check Postgres for runnable jobs missing from Redis. Also runs
    # once at worker startup, which is when a Redis wipe is usually discovered.
    reconcile_interval: float = 60.0
    reconcile_batch: int = 1000


settings = Settings()
