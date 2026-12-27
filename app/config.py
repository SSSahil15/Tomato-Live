from functools import lru_cache
import os
import socket

from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_JWT_SECRETS = frozenset({
    "change-me-in-production-super-secret-key-min-32-chars",
    "change-me",
    "secret",
    "jwt-secret",
    "dev-secret",
})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "Tomato Live"
    env: str = "development"
    debug: bool = False
    eval_mode: bool = False
    log_level: str = "INFO"

    # CORS (comma-separated origins; never use "*" with credentials)
    allowed_origins: str = "http://localhost:3000,http://localhost:8000"

    # PostgreSQL
    database_url: str = "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato"
    database_sync_url: str = "postgresql://tomato:tomato@localhost:5432/tomato"

    # Redis
    redis_url: str = "redis://localhost:6379/0"
    redis_socket_timeout_seconds: float = 5.0
    redis_connect_timeout_seconds: float = 5.0
    redis_health_check_interval_seconds: int = 30

    # JWT
    jwt_secret: str = "change-me-in-production-super-secret-key-min-32-chars"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 1440

    # Payment webhook
    payment_webhook_secret: str = "whsec_aiopen_r2_test"
    payment_webhook_tolerance_seconds: int = 300

    # Dispatch & location settings
    dispatch_stream: str = "dispatch:orders"
    dispatch_group: str = "dispatch-workers"
    dispatch_consumer: str | None = None
    dispatch_search_radius_km: float = 5.0
    dispatch_max_candidates: int = 20
    dispatch_offer_ttl_seconds: int = 30
    dispatch_retry_base_seconds: int = 10
    dispatch_retry_max_seconds: int = 120
    rider_offline_after_seconds: int = 60
    worker_sweep_interval_seconds: float = 1.0
    worker_claim_idle_ms: int = 30_000
    worker_heartbeat_ttl_seconds: int = 30
    rider_default_capacity: int = 2
    rider_assumed_speed_kmh: float = 25.0
    prep_buffer_minutes: int = 5
    sse_keepalive_seconds: int = 15

    # Delay classification thresholds (seconds)
    delay_accept_threshold_seconds: int = 300
    delay_ready_threshold_seconds: int = 900
    delay_dispatch_threshold_seconds: int = 120
    delay_delivery_threshold_seconds: int = 1200

    # Optional external LLM
    llm_provider: str = "deterministic"

    @property
    def allowed_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]

    def resolve_dispatch_consumer(self) -> str:
        if self.dispatch_consumer and self.dispatch_consumer.strip():
            return self.dispatch_consumer.strip()
        return f"worker-{socket.gethostname()}-{os.getpid()}"


def validate_production_security(settings: Settings) -> None:
    """Fail fast in production if JWT_SECRET is missing, weak, or a known placeholder."""
    if settings.env.strip().lower() != "production":
        return

    secret = (settings.jwt_secret or "").strip()
    if not secret:
        raise ValueError("JWT_SECRET must be set when ENV=production")
    if secret in PLACEHOLDER_JWT_SECRETS or secret.lower().startswith("change-me"):
        raise ValueError("JWT_SECRET must not use a placeholder value when ENV=production")
    if len(secret) < 32:
        raise ValueError("JWT_SECRET must be at least 32 characters long when ENV=production")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
