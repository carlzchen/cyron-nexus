"""Service app factory, error handlers, health & metrics endpoints (planner-owned), outbound client (worker-owned)."""

from __future__ import annotations

from collections.abc import Callable, Iterable

import httpx
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from nexus_common.context import new_trace_id, trace_id_var
from nexus_common.errors import NexusError
from nexus_common.observability.logging import setup_logging

ReadinessCheck = Callable[[], bool]
PROBLEM = "application/problem+json"


def _problem(status: int, code: str, title: str, detail: str = "", **extra: object) -> JSONResponse:
    body: dict[str, object] = {
        "type": f"https://nexus.local/errors/{code.lower()}",
        "title": title,
        "status": status,
        "code": code,
        "detail": detail,
        "trace_id": trace_id_var.get(),
    }
    body.update(extra)
    return JSONResponse(body, status_code=status, media_type=PROBLEM)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(NexusError)
    def _nexus(_: Request, exc: NexusError) -> JSONResponse:
        return _problem(exc.status, exc.code, exc.code.replace("_", " ").title(), exc.detail, **exc.extra)

    @app.exception_handler(RequestValidationError)
    def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": [str(x) for x in e.get("loc", ())], "msg": str(e.get("msg", ""))} for e in exc.errors()
        ]
        return _problem(
            422, "VALIDATION_ERROR", "Validation Error", "request validation failed", errors=errors
        )

    @app.exception_handler(Exception)
    def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        return _problem(500, "INTERNAL_ERROR", "Internal Error", type(exc).__name__)


def create_service_app(
    name: str,
    routers: Iterable[tuple[APIRouter, str]] = (),
    readiness_checks: dict[str, ReadinessCheck] | None = None,
) -> FastAPI:
    """Create a FastAPI app with trace-id middleware, error handlers, /healthz, /readyz, /metrics.

    routers: (router, prefix) pairs. readiness_checks: name -> callable returning True when the dependency is up.
    """
    setup_logging(name)
    app = FastAPI(title=name)
    checks = dict(readiness_checks or {})

    @app.middleware("http")
    async def _trace(request: Request, call_next):  # type: ignore[no-untyped-def]
        tid = request.headers.get("X-Request-ID") or new_trace_id()
        token = trace_id_var.set(tid)
        try:
            response: Response = await call_next(request)
        finally:
            trace_id_var.reset(token)
        response.headers["X-Request-ID"] = tid
        return response

    install_error_handlers(app)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok", "service": name}

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> JSONResponse:
        results = {}
        for key, fn in checks.items():
            try:
                results[key] = bool(fn())
            except Exception:
                results[key] = False
        ok = all(results.values())
        return JSONResponse(
            {"status": "ok" if ok else "unavailable", "checks": results}, status_code=200 if ok else 503
        )

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    for router, prefix in routers:
        app.include_router(router, prefix=prefix)
    return app


def client(name: str, base_url: str = "", read_timeout_s: float | None = None) -> httpx.Client:
    """Outbound HTTP client for dependency `name` (a BREAKER_NAMES entry or internal service name):
    timeouts from settings, propagates X-Request-ID, for internal services adds service token + principal headers,
    maps connect errors / 5xx / 429 to TransientError. Worker-owned (task common-resilience)."""
    raise NotImplementedError("task common-resilience")
