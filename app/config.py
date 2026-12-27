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

PLACEHOLDER_WEBHOOK_SECRETS = frozenset({
    "whsec_aiopen_r2_test",
    "whsec_test",
    "change-me",
    "secret",
    "webhook-secret",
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
    dispatch_candidate_hard_limit: int = 200
    dispatch_offer_ttl_seconds: int = 30
    dispatch_retry_base_seconds: int = 10
    dispatch_retry_max_seconds: int = 120
    rider_offline_after_seconds: int = 60
    worker_sweep_interval_seconds: float = 1.0
    worker_claim_idle_ms: int = 30_000
    worker_heartbeat_ttl_seconds: int = 30
    worker_max_concurrency: int = 4
    rider_default_capacity: int = 2
    rider_assumed_speed_kmh: float = 25.0
    prep_buffer_minutes: int = 5
    sse_keepalive_seconds: int = 15

    # Delay classification thresholds (seconds)
    delay_payment_grace_seconds: int = 120
    delay_accept_threshold_seconds: int = 300
    delay_ready_threshold_seconds: int = 900
    delay_dispatch_threshold_seconds: int = 120
    delay_delivery_threshold_seconds: int = 1200

    # Transactional outbox settings
    outbox_batch_size: int = 50
    outbox_max_attempts: int = 8
    outbox_retry_base_seconds: int = 5
    outbox_retry_max_seconds: int = 120
    outbox_claim_timeout_seconds: int = 60

    # Bonus 1: Distributed Redis-backed rate limiting
    rate_limit_enabled: bool = True
    trusted_proxy_ips: str = "127.0.0.1"
    rate_limit_auth_login: int = 20
    rate_limit_auth_register: int = 10
    rate_limit_auth_window_seconds: int = 60
    rate_limit_orders_create: int = 120
    rate_limit_orders_window_seconds: int = 60
    rate_limit_rider_location: int = 120
    rate_limit_rider_location_window_seconds: int = 60
    rate_limit_support_ask: int = 30
    rate_limit_support_window_seconds: int = 60
    rate_limit_payment_webhook: int = 300
    rate_limit_webhook_window_seconds: int = 60

    # Bonus 2: Surge-aware assignment (priority only; never alters customer order totals)
    surge_enabled: bool = True
    surge_demand_window_seconds: int = 300
    surge_min_ready_orders: int = 5
    surge_ratio_threshold: float = 1.5
    surge_max_multiplier: float = 3.0
    surge_distance_penalty_km: float = 1.5
    surge_cache_ttl_seconds: int = 5

    # Bonus 3: Two-order route batching
    batching_enabled: bool = True
    batch_max_pickup_distance_km: float = 1.0
    batch_max_delivery_detour_km: float = 1.5
    batch_candidate_limit: int = 15

    # Optional external LLM
    llm_provider: str = "deterministic"

    @property
    def allowed_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]

    @property
    def trusted_proxy_ips_set(self) -> set[str]:
        return {ip.strip() for ip in self.trusted_proxy_ips.split(",") if ip.strip()}

    def resolve_dispatch_consumer(self) -> str:
        if self.dispatch_consumer and self.dispatch_consumer.strip():
            return self.dispatch_consumer.strip()
        return f"worker-{socket.gethostname()}-{os.getpid()}"


def validate_production_security(
    settings: Settings,
    *,
    require_jwt: bool = True,
    require_webhook: bool = True,
) -> None:
    """Fail fast in production if security configuration is unsafe.

    - ``EVAL_MODE=true`` is strictly forbidden when ``ENV=production``.
    - ``JWT_SECRET`` is required only for services issuing/verifying JWTs (API).
    - ``PAYMENT_WEBHOOK_SECRET`` is required only for services verifying webhooks (API).
    """
    if settings.env.strip().lower() != "production":
        return

    if settings.eval_mode:
        raise ValueError("EVAL_MODE must be false when ENV=production")

    if require_jwt:
        secret = (settings.jwt_secret or "").strip()
        if not secret:
            raise ValueError("JWT_SECRET must be set when ENV=production")
        if secret in PLACEHOLDER_JWT_SECRETS or secret.lower().startswith("change-me"):
            raise ValueError("JWT_SECRET must not use a placeholder value when ENV=production")
        if len(secret) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters long when ENV=production")

    if require_webhook:
        wh_secret = (settings.payment_webhook_secret or "").strip()
        if not wh_secret:
            raise ValueError("PAYMENT_WEBHOOK_SECRET must be set when ENV=production")
        if wh_secret in PLACEHOLDER_WEBHOOK_SECRETS or wh_secret.lower().startswith("change-me"):
            raise ValueError("PAYMENT_WEBHOOK_SECRET must not use a test or placeholder value when ENV=production")
        if len(wh_secret) < 24:
            raise ValueError("PAYMENT_WEBHOOK_SECRET must be at least 24 characters long when ENV=production")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
