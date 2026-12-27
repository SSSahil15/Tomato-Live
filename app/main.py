from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.db import close_engine, init_engine
from app.errors import register_exception_handlers
from app.redis_client import close_redis, init_redis
from app.routers import auth, eval as eval_router, orders, payments, riders, support


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_engine()
    await init_redis()
    try:
        yield
    finally:
        await close_redis()
        await close_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        description="Real-time food order dispatch and live rider tracking backend.",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    register_exception_handlers(app)

    @app.get("/health", tags=["health"])
    async def health() -> dict:
        return {
            "status": "ok",
            "service": settings.app_name,
            "eval_mode": settings.eval_mode,
        }

    app.include_router(auth.router)
    app.include_router(orders.router)
    app.include_router(riders.router)
    app.include_router(payments.router)
    app.include_router(support.router)
    app.include_router(eval_router.router)

    return app


app = create_app()
