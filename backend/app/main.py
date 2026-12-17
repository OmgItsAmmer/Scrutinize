import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.router import api_router
from app.core.access_log import quiet_poll_access_logs
from app.core.config import get_settings, reload_settings
# Trigger reload on env change
reload_settings()
from app.core.database import init_db
from app.middleware.rate_limit import RateLimitMiddleware
from app.models.conversation import ChatConversation, ChatMessage  # noqa: F401
from app.models.file import File  # noqa: F401
from app.models.pipeline_log import (  # noqa: F401
    PipelineRun,
    PipelineStep,
)
from app.models.processing_job import ProcessingJob  # noqa: F401
from app.models.project import Project  # noqa: F401
from app.models.project_tool import ProjectTool  # noqa: F401
from app.models.segment import Segment  # noqa: F401
from app.models.user import ProjectMember, User  # noqa: F401

import os
import socket

logger = logging.getLogger(__name__)


def _is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    if settings.environment == "development":
        quiet_poll_access_logs()
    if not settings.database_url.strip():
        msg = (
            "DATABASE_URL is required. Set it via fly secrets set -a scrutinize-api "
            "DATABASE_URL=..."
        )
        logger.error(msg)
        raise RuntimeError(msg)
    if (
        settings.environment == "production"
        and settings.jwt_secret_key == "change-me-in-production"
    ):
        raise RuntimeError("JWT_SECRET_KEY must be configured in production")
    phoenix_opt = os.getenv("PHOENIX_ENABLED", "").lower()
    should_enable_phoenix = phoenix_opt in ("true", "1") or (
        phoenix_opt != "false" and _is_port_open("localhost", 4317)
    )
    if should_enable_phoenix:
        try:
            from phoenix.otel import register
            from openinference.instrumentation.openai import OpenAIInstrumentor
            register(project_name="scrutinize")
            OpenAIInstrumentor().instrument()
            logger.info("Phoenix OpenTelemetry tracing initialized successfully")
        except Exception as e:
            logger.warning("Failed to initialize Phoenix OpenTelemetry tracing: %s", e)
    else:
        logger.info("Phoenix OpenTelemetry tracing skipped (Phoenix server not detected on port 4317)")

    try:
        init_db()
    except Exception:
        logger.exception("Database init failed — check DATABASE_URL and Neon connectivity")
        raise

    if settings.rerank_enabled:
        try:
            logger.info("Warm up reranker model: %s", settings.rerank_model)
            from app.core import deps
            reranker = deps.get_reranker(settings)
            _ = reranker.model
            logger.info("Reranker model warmed up successfully")
        except Exception as e:
            logger.warning("Failed to warm up reranker: %s", e)

    yield


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        lifespan=lifespan,
    )

    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


    app.include_router(api_router)
    return app


app = create_app()
