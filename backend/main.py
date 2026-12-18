"""Terminator FastAPI application entrypoint."""

import logging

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
from backend.config import get_settings


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Terminator Privacy & Footprint Management API",
        version="0.2.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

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
