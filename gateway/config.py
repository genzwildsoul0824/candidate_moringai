"""All settings come from environment variables."""
import os
from dataclasses import dataclass


def _positive_int(name: str, default: int) -> int:
    value = int(os.environ.get(name, default))
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value


@dataclass(frozen=True)
class Settings:
    database_url: str
    db_pool_size: int
    tool_timeout_ms: int
    max_attempts: int
    retry_base_ms: int
    rate_limit_per_minute: int
    log_level: str


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ["DATABASE_URL"],
        db_pool_size=_positive_int("DB_POOL_SIZE", 20),
        tool_timeout_ms=_positive_int("TOOL_TIMEOUT_MS", 5000),
        max_attempts=_positive_int("MAX_ATTEMPTS", 3),
        retry_base_ms=_positive_int("RETRY_BASE_MS", 200),
        rate_limit_per_minute=_positive_int("RATE_LIMIT_PER_MINUTE", 10),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    )
