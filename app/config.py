from functools import lru_cache
import ipaddress
import os
import socket
from urllib.parse import urlparse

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

PLACEHOLDER_DB_PASSWORDS = frozenset({
    "",
    "tomato",
    "postgres",
    "password",
    "change-me",
    "secret",
})

PLACEHOLDER_REDIS_PASSWORDS = frozenset({
    "",
    "redis",
    "password",
    "change-me",
    "secret",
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
    redis_password: str = ""
    redis_allow_unauthenticated_internal: bool = False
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
    dispatch_dlq_stream: str = "dispatch:orders:dlq"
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
    worker_max_retries: int = 5
    worker_queue_maxsize: int = 0  # 0 = auto (max(worker_max_concurrency * 2, 1))
    worker_shutdown_timeout_seconds: float = 15.0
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

    # Support AI (Groq OpenAI-compatible Chat Completions + dynamic tool calling)
    llm_provider: str = "deterministic"  # "groq" or "deterministic"
    llm_api_key: str = ""
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = "openai/gpt-oss-120b"
    llm_timeout_seconds: float = 20.0
    llm_max_tool_rounds: int = 4

    @property
    def allowed_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]

    @property
    def trusted_proxy_ips_set(self) -> set[str]:
        return {ip.strip() for ip in self.trusted_proxy_ips.split(",") if ip.strip()}

    @property
    def trusted_proxy_networks(self) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for entry in self.trusted_proxy_ips_set:
            if entry == "*":
                continue
            try:
                networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                continue
        return networks

    def is_trusted_proxy_ip(self, peer_ip: str | None) -> bool:
        if not peer_ip:
            return False
        candidate = peer_ip.strip()
        if not candidate or candidate == "*":
            return False
        if candidate in self.trusted_proxy_ips_set:
            return True
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            return False
        return any(addr in net for net in self.trusted_proxy_networks)

    def resolve_dispatch_consumer(self) -> str:
        if self.dispatch_consumer and self.dispatch_consumer.strip():
            return self.dispatch_consumer.strip()
        return f"worker-{socket.gethostname()}-{os.getpid()}"


def _is_internal_redis_host(hostname: str | None) -> bool:
    """Return True if hostname is a private/loopback IP or single-label internal service name.

    Matches Render internal Key Value hostnames (e.g. ``red-xxxxxxxxxxxxxxxxxxxx``),
    Docker/Kubernetes internal service names without dots, and RFC1918/loopback IPs.
    Public domain names (containing dots) are always rejected.
    """
    if not hostname:
        return False
    host = hostname.strip().lower()
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_private or addr.is_loopback
    except ValueError:
        pass
    if "." in host:
        return False
    return host.startswith("red-") or host == "localhost"


def _validate_positive_and_ordered_settings(settings: Settings) -> None:
    if settings.jwt_expire_minutes <= 0:
        raise ValueError("JWT_EXPIRE_MINUTES must be > 0")
    if settings.payment_webhook_tolerance_seconds <= 0:
        raise ValueError("PAYMENT_WEBHOOK_TOLERANCE_SECONDS must be > 0")
    if settings.sse_keepalive_seconds <= 0:
        raise ValueError("SSE_KEEPALIVE_SECONDS must be > 0")
    if settings.rider_offline_after_seconds <= 0:
        raise ValueError("RIDER_OFFLINE_AFTER_SECONDS must be > 0")
    if settings.dispatch_retry_max_seconds < settings.dispatch_retry_base_seconds:
        raise ValueError("DISPATCH_RETRY_MAX_SECONDS must be >= DISPATCH_RETRY_BASE_SECONDS")
    if settings.outbox_retry_max_seconds < settings.outbox_retry_base_seconds:
        raise ValueError("OUTBOX_RETRY_MAX_SECONDS must be >= OUTBOX_RETRY_BASE_SECONDS")
    if settings.worker_max_concurrency < 1:
        raise ValueError("WORKER_MAX_CONCURRENCY must be >= 1")
    if settings.worker_max_retries < 1:
        raise ValueError("WORKER_MAX_RETRIES must be >= 1")
    if settings.worker_shutdown_timeout_seconds <= 0:
        raise ValueError("WORKER_SHUTDOWN_TIMEOUT_SECONDS must be > 0")


def validate_production_security(
    settings: Settings,
    *,
    require_jwt: bool = True,
    require_webhook: bool = True,
) -> None:
    """Fail fast on invalid settings and unsafe production security configuration.

    - ``EVAL_MODE=true`` is strictly forbidden when ``ENV=production``.
    - ``JWT_SECRET`` is required only for services issuing/verifying JWTs (API).
    - ``PAYMENT_WEBHOOK_SECRET`` is required only for services verifying webhooks (API).
    - Placeholder DB/Redis credentials and wildcard ``TRUSTED_PROXY_IPS`` are rejected in production.
    - Secret values are never included in error messages.
    """
    _validate_positive_and_ordered_settings(settings)

    if settings.env.strip().lower() != "production":
        return

    if settings.eval_mode:
        raise ValueError("EVAL_MODE must be false when ENV=production")

    # Validate TRUSTED_PROXY_IPS strictly in production (no wildcards, valid IP/CIDR only)
    for entry in settings.trusted_proxy_ips_set:
        if entry == "*":
            raise ValueError("TRUSTED_PROXY_IPS must not contain wildcard '*' when ENV=production")
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError as exc:
            raise ValueError("TRUSTED_PROXY_IPS contains an invalid IP or CIDR entry") from exc

    # Validate DATABASE_URL does not use default/empty credentials in production
    parsed_db = urlparse(settings.database_url or "")
    db_pass = (parsed_db.password or "").strip()
    if db_pass in PLACEHOLDER_DB_PASSWORDS or db_pass.lower().startswith("change-me"):
        raise ValueError("DATABASE_URL must use a non-default password when ENV=production")

    # Validate Redis authentication is configured in production.
    # Unauthenticated connections are rejected by default, and only allowed when
    # REDIS_ALLOW_UNAUTHENTICATED_INTERNAL=true is explicitly set for a private
    # non-TLS internal Key Value hostname (e.g. Render redis://red-...:6379).
    parsed_redis = urlparse(settings.redis_url or "")
    redis_scheme = (parsed_redis.scheme or "").lower()
    redis_pass = (parsed_redis.password or settings.redis_password or "").strip()
    if redis_pass in PLACEHOLDER_REDIS_PASSWORDS or redis_pass.lower().startswith("change-me"):
        allow_internal = (
            redis_pass == ""
            and settings.redis_allow_unauthenticated_internal
            and redis_scheme == "redis"
            and _is_internal_redis_host(parsed_redis.hostname)
        )
        if not allow_internal:
            raise ValueError("Redis password must be set via REDIS_URL or REDIS_PASSWORD when ENV=production")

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
