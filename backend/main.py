"""Terminator FastAPI application entrypoint."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

from backend.api import (
    routes_campaigns,
    routes_consents,
    routes_footprints,
    routes_health,
    routes_messages,
    routes_profiles,
    routes_sessions,
    routes_vault,
)
from backend.api.deps import get_repository
from backend.config import get_settings

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    try:
        override = app.dependency_overrides.get(get_repository)
        repo = override() if callable(override) else get_repository(get_settings())
        reclaimed = repo.reconcile_orphaned_execution_jobs()
        if reclaimed:
            logger.info("Reconciled %d orphaned execution job(s) on startup.", reclaimed)
    except Exception as exc:  # noqa: BLE001 - startup must not crash when DB is offline/unmigrated
        logger.warning("Skipped orphaned execution job recovery on startup (%s).", type(exc).__name__)

    try:
        from agents.shared.orchestration.llm_adapter import run_model_check

        check = await run_model_check()
        if check["key_accepted"]:
            logger.info(
                "Model check: provider=%s key=%s http=%s model_found=%s",
                check["provider"],
                check["key_shape"],
                check["http_status"],
                check["model_in_listing"],
            )
            if check["model_in_listing"] is False:
                alts = check["alternatives"]
                logger.warning(
                    "Configured model '%s' absent from listing; alternatives: %s",
                    check["model"],
                    ", ".join(alts[:5]) if alts else "none",
                )
        else:
            logger.info(
                "Model check: provider=%s key rejected (%s)",
                check["provider"],
                check["key_rejection_reason"],
            )
    except Exception as exc:  # noqa: BLE001 - never fail startup
        logger.info("Model check skipped on startup (%s).", type(exc).__name__)

    yield


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Terminator Privacy & Footprint Management API",
        version="0.2.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=_lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _extension_cors_middleware(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/v1/accounts/vault/") and path.endswith("/import-from-extension"):
            override = app.dependency_overrides.get(get_settings)
            active_settings = override() if callable(override) else settings
            origin = request.headers.get("origin", "")
            allowed_ext = active_settings.extension_cors_origin_list
            is_allowed_ext = bool(origin) and origin in allowed_ext
            if request.method == "OPTIONS":
                headers: dict[str, str] = {}
                if is_allowed_ext:
                    headers["Access-Control-Allow-Origin"] = origin
                    headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
                    headers["Access-Control-Allow-Headers"] = "Content-Type"
                    headers["Access-Control-Allow-Credentials"] = "false"
                    headers["Vary"] = "Origin"
                return JSONResponse(status_code=204 if is_allowed_ext else 403, content=None, headers=headers)
            response = await call_next(request)
            if is_allowed_ext:
                response.headers["Access-Control-Allow-Origin"] = origin
                response.headers["Access-Control-Allow-Credentials"] = "false"
                response.headers["Vary"] = "Origin"
            return response
        return await call_next(request)

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        origin = request.headers.get("origin", "")
        headers: dict[str, str] = {}
        if origin and origin in settings.cors_origin_list:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Access-Control-Allow-Credentials"] = "true"
        return JSONResponse(
            status_code=500,
            content={"detail": f"Internal server error: {type(exc).__name__}"},
            headers=headers,
        )

    api_prefix = "/api/v1"
    app.include_router(routes_health.router, prefix=api_prefix)
    app.include_router(routes_profiles.router, prefix=api_prefix)
    app.include_router(routes_vault.router, prefix=api_prefix)
    app.include_router(routes_sessions.router, prefix=api_prefix)
    app.include_router(routes_campaigns.router, prefix=api_prefix)
    app.include_router(routes_messages.router, prefix=api_prefix)
    app.include_router(routes_consents.router, prefix=api_prefix)
    app.include_router(routes_footprints.router, prefix=api_prefix)

    return app


app = create_app()
