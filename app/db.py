from collections.abc import AsyncGenerator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


def normalize_database_url(database_url: str) -> str:
    """Normalize PostgreSQL URL schemes for SQLAlchemy's asyncpg driver.

    - Converts ``postgres://`` and ``postgresql://`` to ``postgresql+asyncpg://``.
    - Leaves ``postgresql+asyncpg://`` and ``sqlite...`` URLs unchanged (no double conversion).
    - Translates libpq ``sslmode=<value>`` query parameters to asyncpg-compatible
      ``ssl=<value>`` when ``ssl`` is not already present.
    - Preserves credentials, host, port, database name, query parameters, and fragment.
    """
    raw = (database_url or "").strip()
    if not raw:
        return raw

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme in ("postgres", "postgresql"):
        scheme = "postgresql+asyncpg"
    elif scheme != "postgresql+asyncpg":
        return raw

    query = parts.query
    if query:
        params = parse_qsl(query, keep_blank_values=True)
        has_ssl = any(k == "ssl" for k, _ in params)
        if not has_ssl and any(k == "sslmode" for k, _ in params):
            params = [("ssl" if k == "sslmode" else k, v) for k, v in params]
            query = urlencode(params)

    return urlunsplit((scheme, parts.netloc, parts.path, query, parts.fragment))


class Base(DeclarativeBase):
    pass


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def init_engine(database_url: str | None = None) -> AsyncEngine:
    global _engine, _session_factory
    url = normalize_database_url(database_url or get_settings().database_url)
    kwargs: dict = {"pool_pre_ping": True}
    if not url.startswith("sqlite"):
        kwargs.update({"pool_size": 20, "max_overflow": 20})
    _engine = create_async_engine(url, **kwargs)
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False, class_=AsyncSession)
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        return init_engine()
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        init_engine()
    assert _session_factory is not None
    return _session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def close_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
