import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.requests import Request
import yaml

from app.config import Settings, get_settings, validate_production_security
from app.rate_limit import check_rate_limit, extract_client_ip
from app.redis_client import _build_redis_client, atomic_update_rider_location, rider_meta_key

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_request(peer_ip: str, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/test",
        "headers": raw_headers,
        "client": (peer_ip, 12345),
    }
    return Request(scope)


def test_extract_client_ip_trusted_proxy_and_spoofing_protection(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1,172.16.0.0/12")
    get_settings.cache_clear()
    try:
        # 1. Direct request from untrusted client ignores spoofed X-Forwarded-For / X-Real-IP
        req_direct = _make_request(
            "203.0.113.50",
            headers={"X-Forwarded-For": "1.2.3.4", "X-Real-IP": "5.6.7.8"},
        )
        assert extract_client_ip(req_direct) == "203.0.113.50"

        # 2. Request through trusted Docker CIDR proxy uses real client IP
        req_client_a = _make_request("172.18.0.5", headers={"X-Forwarded-For": "198.51.100.10"})
        req_client_b = _make_request("172.18.0.5", headers={"X-Forwarded-For": "198.51.100.20"})
        assert extract_client_ip(req_client_a) == "198.51.100.10"
        assert extract_client_ip(req_client_b) == "198.51.100.20"

        # 3. Forged leftmost XFF entry is ignored by walking right-to-left past trusted hops
        req_spoofed = _make_request(
            "172.18.0.5",
            headers={"X-Forwarded-For": "1.1.1.1, 198.51.100.99, 172.18.0.2"},
        )
        assert extract_client_ip(req_spoofed) == "198.51.100.99"

        # 4. Falls back to X-Real-IP when peer is trusted and XFF is absent
        req_real_ip = _make_request("127.0.0.1", headers={"X-Real-IP": "198.51.100.77"})
        assert extract_client_ip(req_real_ip) == "198.51.100.77"

        # 5. Untrusted proxy IP cannot spoof client IP
        req_untrusted_proxy = _make_request("10.99.0.1", headers={"X-Forwarded-For": "198.51.100.10"})
        assert extract_client_ip(req_untrusted_proxy) == "10.99.0.1"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_two_clients_behind_trusted_proxy_have_independent_rate_limits(fake_redis, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "172.16.0.0/12")
    get_settings.cache_clear()
    try:
        ip_a = extract_client_ip(_make_request("172.18.0.9", {"X-Forwarded-For": "203.0.113.1"}))
        ip_b = extract_client_ip(_make_request("172.18.0.9", {"X-Forwarded-For": "203.0.113.2"}))
        assert ip_a != ip_b

        r1 = await check_rate_limit(fake_redis, "login", ip_a, limit=1, window_seconds=60)
        r2 = await check_rate_limit(fake_redis, "login", ip_a, limit=1, window_seconds=60)
        r3 = await check_rate_limit(fake_redis, "login", ip_b, limit=1, window_seconds=60)

        assert r1.allowed is True
        assert r2.allowed is False
        assert r3.allowed is True
    finally:
        get_settings.cache_clear()


def test_production_validation_rejects_weak_db_redis_proxy_and_never_leaks_secrets():
    base_kwargs = {
        "env": "production",
        "eval_mode": False,
        "jwt_secret": "j" * 40,
        "payment_webhook_secret": "w" * 32,
        "database_url": "postgresql+asyncpg://produser:S3cureDbPass!2026@db:5432/tomato_prod",
        "redis_url": "redis://redis:6379/0",
        "redis_password": "S3cureRedisPass!2026",
        "trusted_proxy_ips": "10.0.0.0/8",
    }
    # Valid config passes
    validate_production_security(Settings(**base_kwargs))

    # Wildcard TRUSTED_PROXY_IPS rejected
    with pytest.raises(ValueError, match="wildcard"):
        validate_production_security(Settings(**{**base_kwargs, "trusted_proxy_ips": "*"}))

    # Invalid CIDR rejected
    with pytest.raises(ValueError, match="invalid IP or CIDR"):
        validate_production_security(Settings(**{**base_kwargs, "trusted_proxy_ips": "not-an-ip"}))

    # Default DB password rejected without printing secret
    with pytest.raises(ValueError, match="DATABASE_URL") as db_exc:
        validate_production_security(
            Settings(**{**base_kwargs, "database_url": "postgresql+asyncpg://tomato:tomato@db:5432/tomato"})
        )
    assert "tomato" not in str(db_exc.value)

    # Missing Redis password rejected
    with pytest.raises(ValueError, match="Redis password"):
        validate_production_security(Settings(**{**base_kwargs, "redis_password": ""}))

    # Redis password provided in URL passes even when redis_password field is empty
    validate_production_security(
        Settings(**{**base_kwargs, "redis_password": "", "redis_url": "redis://:UrlRedisPass!99@redis:6379/0"})
    )

    # Contradictory retry ordering rejected even in dev
    with pytest.raises(ValueError, match="DISPATCH_RETRY_MAX_SECONDS"):
        validate_production_security(
            Settings(env="development", dispatch_retry_base_seconds=30, dispatch_retry_max_seconds=10)
        )
    with pytest.raises(ValueError, match="OUTBOX_RETRY_MAX_SECONDS"):
        validate_production_security(
            Settings(env="development", outbox_retry_base_seconds=30, outbox_retry_max_seconds=10)
        )


def test_build_redis_client_applies_redis_password_when_url_has_none(monkeypatch):
    monkeypatch.setenv("REDIS_PASSWORD", "test-redis-secret")
    get_settings.cache_clear()
    try:
        with patch("app.redis_client.Redis.from_url") as mock_from_url:
            _build_redis_client("redis://redis:6379/0")
            _, kwargs = mock_from_url.call_args
            assert kwargs.get("password") == "test-redis-secret"

            _build_redis_client("redis://:url-secret@redis:6379/0")
            _, kwargs2 = mock_from_url.call_args
            assert "password" not in kwargs2
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_fakeredis_fallback_atomic_location_serialized_under_concurrency(fake_redis):
    from redis.exceptions import ResponseError

    rider_id = "rider-fallback-lock"
    base_ts = datetime(2026, 12, 27, 13, 0, 0, tzinfo=timezone.utc).timestamp()

    async def fake_eval(*_args, **_kwargs):
        raise ResponseError("unknown command 'eval'")

    with patch.object(fake_redis, "eval", side_effect=fake_eval):
        tasks = [
            atomic_update_rider_location(
                fake_redis,
                rider_id=rider_id,
                lat=12.97 + i * 0.001,
                lng=77.59 + i * 0.001,
                effective_ts=base_ts + (1 if i % 2 == 0 else i),
                effective_iso=datetime.fromtimestamp(base_ts + (1 if i % 2 == 0 else i), tz=timezone.utc).isoformat(),
                version=i,
                ttl_seconds=120,
            )
            for i in [5, 2, 9, 1, 7, 4, 8, 3, 6]
        ]
        await asyncio.gather(*tasks)

    meta = await fake_redis.hgetall(rider_meta_key(rider_id))
    assert float(meta["last_seen_ts"]) == base_ts + 9
    assert meta["version"] == "9"


def test_nginx_and_compose_security_configuration():
    nginx_text = (REPO_ROOT / "portal" / "nginx.conf").read_text(encoding="utf-8")
    assert "$proxy_add_x_forwarded_for" not in nginx_text
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in nginx_text
    assert "http://api:${API_PORT}" in nginx_text

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    # Network isolation
    assert set(services["portal"]["networks"]) == {"edge"}
    assert set(services["api"]["networks"]) == {"edge", "backend"}
    assert set(services["worker"]["networks"]) == {"backend"}
    assert set(services["postgres"]["networks"]) == {"backend"}
    assert set(services["redis"]["networks"]) == {"backend"}
    assert set(services["migrate"]["networks"]) == {"backend"}

    # Critical env vars passed consistently to api and worker
    api_env = services["api"]["environment"]
    for key in (
        "TRUSTED_PROXY_IPS",
        "FORWARDED_ALLOW_IPS",
        "RATE_LIMIT_ENABLED",
        "JWT_ALGORITHM",
        "JWT_EXPIRE_MINUTES",
        "PAYMENT_WEBHOOK_TOLERANCE_SECONDS",
        "SSE_KEEPALIVE_SECONDS",
        "DELAY_PAYMENT_GRACE_SECONDS",
        "REDIS_PASSWORD",
    ):
        assert key in api_env, f"Missing {key} in api environment"
    assert "REDIS_PASSWORD" in services["worker"]["environment"]
    assert "API_PORT" in services["portal"]["environment"]
