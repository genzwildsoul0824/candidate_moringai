"""All settings come from environment variables."""
import os
from dataclasses import dataclass


def _positive_int(name: str, default: int) -> int:
    value = int(os.environ.get(name, default))
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise ValueError(f"{name} must be set")
    return value


@dataclass(frozen=True)
class Settings:
    database_url: str
    admin_token: str
    audit_hmac_key: str
    credential_key: str
    seed_file: str | None
    db_pool_size: int
    tool_timeout_ms: int
    max_attempts: int
    retry_base_ms: int
    rate_limit_per_minute: int
    duplicate_wait_ms: int
    instance_wait_ms: int
    audit_fast_interval_s: int
    audit_full_interval_s: int
    approval_ttl_ms: int
    breaker_failures: int
    breaker_cooldown_ms: int
    max_body_bytes: int
    max_json_depth: int
    max_output_bytes: int
    log_level: str


def load_settings() -> Settings:
    return Settings(
        database_url=_required("DATABASE_URL"),
        admin_token=_required("ADMIN_TOKEN"),
        audit_hmac_key=_required("AUDIT_HMAC_KEY"),
        credential_key=_required("CREDENTIAL_KEY"),
        seed_file=os.environ.get("SEED_FILE") or None,
        db_pool_size=_positive_int("DB_POOL_SIZE", 20),
        tool_timeout_ms=_positive_int("TOOL_TIMEOUT_MS", 5000),
        max_attempts=_positive_int("MAX_ATTEMPTS", 3),
        retry_base_ms=_positive_int("RETRY_BASE_MS", 200),
        rate_limit_per_minute=_positive_int("RATE_LIMIT_PER_MINUTE", 10),
        duplicate_wait_ms=_positive_int("DUPLICATE_WAIT_MS", 60_000),
        instance_wait_ms=_positive_int("INSTANCE_WAIT_MS", 30_000),
        audit_fast_interval_s=_positive_int("AUDIT_FAST_INTERVAL_S", 60),
        audit_full_interval_s=_positive_int("AUDIT_FULL_INTERVAL_S", 86_400),
        approval_ttl_ms=_positive_int("APPROVAL_TTL_MS", 600_000),
        breaker_failures=_positive_int("BREAKER_FAILURES", 5),
        breaker_cooldown_ms=_positive_int("BREAKER_COOLDOWN_MS", 10_000),
        max_body_bytes=_positive_int("MAX_BODY_BYTES", 256_000),
        max_json_depth=_positive_int("MAX_JSON_DEPTH", 20),
        max_output_bytes=_positive_int("MAX_OUTPUT_BYTES", 1_000_000),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    )
