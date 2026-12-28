"""FastAPI app: POST /complete and GET /health (port 8200, internal only)."""

from __future__ import annotations

import logging
import os
from functools import cache

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis import Redis
from sqlalchemy import create_engine

from shared.contracts import Expert
from shared.db.session import get_database_url

from .config import expert_provider_name, load_config, provider_name, resolve_model
from .providers import get_provider
from .service import CompleteRequest, CompleteResponse, Gateway, GatewayError
from .stores import CacheStore, CallLog, InMemoryCache, InMemoryCallLog, RedisCache, SqlCallLog

logger = logging.getLogger(__name__)


@cache
def default_gateway(own_provider: str | None = None) -> Gateway:
    """Build the gateway from env: Redis cache and Postgres log when configured.

    `own_provider` is an expert's LLM_PROVIDER_<EXPERT>; None means the shared LLM_PROVIDER.
    """
    redis_url = os.environ.get("REDIS_URL", "").strip()
    cache: CacheStore = RedisCache(Redis.from_url(redis_url)) if redis_url else InMemoryCache()
    call_log: CallLog
    # DEFAULT: with no DATABASE_URL the log is in memory (lost on restart), with a warning.
    if os.environ.get("DATABASE_URL", "").strip():
        call_log = SqlCallLog(create_engine(get_database_url()))
    else:
        logger.warning("DATABASE_URL not set: llm_calls and spend are kept in memory only")
        call_log = InMemoryCallLog()
    config = load_config()
    provider = own_provider or provider_name()
    return Gateway(
        get_provider(provider, config.provider_request),
        config,
        cache,
        call_log,
        model=resolve_model(config, provider, shared=own_provider is None),
    )


def create_app(gateway: Gateway | None = None) -> FastAPI:
    """Create the app; tests pass a Gateway built with in-memory stores."""
    app = FastAPI(title="PipelineIQ LLM gateway")
    app.state.gateway = gateway

    def current(request: Request, expert: str) -> Gateway:
        gw: Gateway | None = request.app.state.gateway
        return gw if gw is not None else default_gateway(expert_provider_name(expert))

    @app.exception_handler(GatewayError)
    async def _refusal(_request: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.body)

    @app.post("/complete")
    def post_complete(body: CompleteRequest, request: Request) -> CompleteResponse:
        """Validated JSON answer for the request (cached, capped, logged)."""
        return current(request, body.expert).complete(body)

    @app.get("/health")
    def get_health() -> dict[str, str]:
        """Liveness plus the active provider, and each expert that has its own."""
        own = {
            f"provider_{e.value}": name for e in Expert if (name := expert_provider_name(e.value))
        }
        return {"status": "ok", "provider": provider_name(), **own}

    return app


app = create_app()
