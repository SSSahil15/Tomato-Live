from contextlib import asynccontextmanager
import logging
from typing import Annotated
import uuid

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings, validate_production_security
from app.db import close_engine, get_db, init_engine
from app.errors import register_exception_handlers
from app.redis_client import close_redis, get_redis, init_redis
from app.routers import auth, eval as eval_router, orders, payments, riders, support

logger = logging.getLogger("tomato.api")


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=getattr(logging, level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    validate_production_security(settings, require_jwt=True, require_webhook=True)
    init_engine()
    await init_redis()
    logger.info("Tomato Live API started (env=%s, eval_mode=%s)", settings.env, settings.eval_mode)
    try:
        yield
    finally:
        await close_redis()
        await close_engine()
        logger.info("Tomato Live API stopped")


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        description="Real-time food order dispatch and live rider tracking backend.",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    origins = settings.allowed_origins_list
    allow_credentials = bool(origins) and "*" not in origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    register_exception_handlers(app)

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.get("/health", tags=["health"])
    async def health() -> dict:
        return {
            "status": "ok",
            "service": settings.app_name,
            "eval_mode": settings.eval_mode,
        }

    @app.get("/ready", tags=["health"])
    async def ready(
        db: Annotated[AsyncSession, Depends(get_db)],
        redis: Annotated[Redis, Depends(get_redis)],
    ) -> JSONResponse:
        checks: dict[str, str] = {"database": "ok", "redis": "ok"}
        healthy = True

        try:
            await db.execute(text("SELECT 1"))
        except Exception as exc:
            healthy = False
            checks["database"] = "unavailable"
            logger.warning("Readiness database check failed: %s", exc)

        try:
            pong = await redis.ping()
            if not pong:
                healthy = False
                checks["redis"] = "unavailable"
        except Exception as exc:
            healthy = False
            checks["redis"] = "unavailable"
            logger.warning("Readiness redis check failed: %s", exc)

        status_code = 200 if healthy else 503
        return JSONResponse(
            status_code=status_code,
            content={"status": "ready" if healthy else "not_ready", "checks": checks},
        )

    app.include_router(auth.router)
    app.include_router(orders.router)
    app.include_router(riders.router)
    app.include_router(payments.router)
    app.include_router(support.router)
    app.include_router(eval_router.router)

    return app


app = create_app()
