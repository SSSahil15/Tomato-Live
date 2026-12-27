import pytest

from app.config import Settings, validate_production_security
from app.db import normalize_database_url


def _prod_settings(**overrides) -> Settings:
    defaults = {
        "env": "production",
        "eval_mode": False,
        "database_url": "postgresql://user:s3cr3t-db-pass@dpg-abc123.oregon-postgres.render.com/tomato",
        "redis_url": "rediss://default:s3cr3t-redis-pass@red-abc123.oregon-keyvalue.render.com:6379",
        "redis_password": "",
        "redis_allow_unauthenticated_internal": False,
        "jwt_secret": "a-very-long-production-jwt-secret-key-0123456789",
        "payment_webhook_secret": "whsec_prod_valid_secret_value_012345",
        "trusted_proxy_ips": "127.0.0.1",
    }
    defaults.update(overrides)
    return Settings(**defaults)


class TestDatabaseUrlNormalization:
    def test_converts_postgres_scheme(self):
        raw = "postgres://app_user:p%40ss@dpg-123.render.com:5432/mydb?sslmode=require&application_name=tomato"
        assert (
            normalize_database_url(raw)
            == "postgresql+asyncpg://app_user:p%40ss@dpg-123.render.com:5432/mydb?ssl=require&application_name=tomato"
        )

    def test_converts_postgresql_scheme(self):
        raw = "postgresql://app_user:secret@db.internal:5432/tomato"
        assert normalize_database_url(raw) == "postgresql+asyncpg://app_user:secret@db.internal:5432/tomato"

    def test_does_not_double_convert_asyncpg(self):
        raw = "postgresql+asyncpg://app_user:secret@db.internal:5432/tomato?ssl=require"
        assert normalize_database_url(raw) == raw

    def test_preserves_existing_ssl_param(self):
        raw = "postgresql://u:p@host:5432/db?ssl=verify-full&sslmode=require"
        assert normalize_database_url(raw) == "postgresql+asyncpg://u:p@host:5432/db?ssl=verify-full&sslmode=require"

    def test_leaves_sqlite_unchanged(self):
        raw = "sqlite+aiosqlite:///./test.db"
        assert normalize_database_url(raw) == raw

    def test_handles_empty_string(self):
        assert normalize_database_url("") == ""

    def test_alembic_configparser_escapes_percent_without_double_escaping(self):
        from alembic.config import Config

        raw = "postgres://app_user:p%40ss%2Fword@dpg-123.render.com:5432/mydb?sslmode=require"
        normalized = normalize_database_url(raw)
        assert normalized == "postgresql+asyncpg://app_user:p%40ss%2Fword@dpg-123.render.com:5432/mydb?ssl=require"

        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", normalized.replace("%", "%%"))

        assert cfg.get_main_option("sqlalchemy.url") == normalized
        section = cfg.get_section(cfg.config_ini_section, {})
        assert section["sqlalchemy.url"] == normalized
        assert "%%" not in section["sqlalchemy.url"]


class TestRedisProductionValidation:
    def test_authenticated_redis_passes(self):
        validate_production_security(_prod_settings())

    def test_authenticated_via_redis_password_env_passes(self):
        s = _prod_settings(
            redis_url="redis://red-abc123:6379",
            redis_password="strong-internal-redis-password",
        )
        validate_production_security(s)

    def test_unauthenticated_rejected_by_default(self):
        s = _prod_settings(
            redis_url="redis://red-abc1234567890:6379",
            redis_allow_unauthenticated_internal=False,
        )
        with pytest.raises(ValueError, match="Redis password must be set"):
            validate_production_security(s)

    def test_unauthenticated_render_internal_allowed_with_opt_in(self):
        s = _prod_settings(
            redis_url="redis://red-abc1234567890:6379",
            redis_allow_unauthenticated_internal=True,
        )
        validate_production_security(s)

    def test_unauthenticated_external_domain_still_rejected_with_opt_in(self):
        s = _prod_settings(
            redis_url="redis://redis.example.com:6379",
            redis_allow_unauthenticated_internal=True,
        )
        with pytest.raises(ValueError, match="Redis password must be set"):
            validate_production_security(s)

    def test_unauthenticated_tls_url_still_rejected_with_opt_in(self):
        s = _prod_settings(
            redis_url="rediss://red-abc1234567890:6379",
            redis_allow_unauthenticated_internal=True,
        )
        with pytest.raises(ValueError, match="Redis password must be set"):
            validate_production_security(s)

    def test_placeholder_password_rejected_even_with_opt_in(self):
        s = _prod_settings(
            redis_url="redis://default:change-me@red-abc1234567890:6379",
            redis_allow_unauthenticated_internal=True,
        )
        with pytest.raises(ValueError, match="Redis password must be set"):
            validate_production_security(s)


class TestProxySecurityValidation:
    def test_wildcard_trusted_proxy_rejected_in_production(self):
        with pytest.raises(ValueError, match="wildcard"):
            validate_production_security(_prod_settings(trusted_proxy_ips="*"))

    def test_invalid_trusted_proxy_rejected_in_production(self):
        with pytest.raises(ValueError, match="invalid IP or CIDR"):
            validate_production_security(_prod_settings(trusted_proxy_ips="not-an-ip"))

    def test_valid_cidr_trusted_proxy_accepted(self):
        validate_production_security(_prod_settings(trusted_proxy_ips="127.0.0.1,10.0.0.0/8"))
