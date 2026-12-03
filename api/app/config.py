from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    redis_host: str = "localhost"
    redis_port: int = 6379
    db_host: str = "localhost"
    db_port: int = 5432
    db_user: str = "chaos"
    db_password: str = "chaos"
    db_name: str = "chaosdb"

    # ── Connection pool ──────────────────────────────────────
    pg_pool_min: int = 5
    pg_pool_max: int = 20

    # ── Application-level timeouts (seconds) ─────────────────
    pg_command_timeout: float = 5.0
    pg_connect_timeout: float = 5.0
    redis_socket_timeout: float = 3.0
    redis_socket_connect_timeout: float = 3.0
    redis_retry_on_timeout: bool = True

    # ── Retry policy ─────────────────────────────────────────
    retry_attempts: int = 3
    retry_min_wait: float = 0.3
    retry_max_wait: float = 2.0

    # ── Circuit breaker ──────────────────────────────────────
    cb_failure_threshold: int = 3
    cb_recovery_timeout: float = 15.0

    @property
    def dsn(self) -> str:
        return (
            f"postgresql://{self.db_user}:{self.db_password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )


settings = Settings()
