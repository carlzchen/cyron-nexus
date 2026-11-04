"""Service app factory, error handlers, health & metrics endpoints (planner-owned), outbound client (worker-owned)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from nexus_common.auth import PRINCIPAL_HEADER, SERVICE_TOKEN_HEADER
from nexus_common.config import get_settings
from nexus_common.context import new_trace_id, trace_id_var
from nexus_common.errors import NexusError, TransientError
from nexus_common.observability.logging import setup_logging

ReadinessCheck = Callable[[], bool]
PROBLEM = "application/problem+json"

#: Services addressed with the shared service token (architecture.md 4.2).
INTERNAL_SERVICE_NAMES: tuple[str, ...] = (
    "gateway",
    "ingest",
    "registry",
    "graph",
    "rules",
    "agent",
    "vault",
)
#: Native services that require the service token but never receive the caller's principal (contracts/internal.yaml:
#: model_server only listens on 127.0.0.1 and checks X-Nexus-Service-Token).
TOKEN_ONLY_SERVICE_NAMES: tuple[str, ...] = ("model_server",)
#: Exchange downloads get a longer read timeout (architecture.md 4.6).
EXCHANGE_NAMES: tuple[str, ...] = ("sse", "szse", "bse", "hkex")
EXCHANGE_READ_TIMEOUT_S = 120.0
REQUEST_ID_HEADER = "X-Request-ID"

#: Encoded X-Nexus-Principal for outbound internal calls, bound per request by the gateway
#: (`encode_principal_header` from nexus_common.auth); never sent to third-party providers.
#: A callable is re-invoked for every request: the header expires after
#: PRINCIPAL_HEADER_MAX_TTL_S (60 s), so a long rule run must not reuse the one minted at its start.
principal_header_var: ContextVar[str | Callable[[], str]] = ContextVar("principal_header", default="")


@contextmanager
def outbound_principal(encoded_header: str | Callable[[], str]) -> Iterator[None]:
    """Bind X-Nexus-Principal for outbound internal calls; pass a callable to re-sign per request."""
    token = principal_header_var.set(encoded_header)
    try:
        yield
    finally:
        principal_header_var.reset(token)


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


def _service_base_url(name: str) -> str:
    """Configured base URL for a dependency name ("" when the caller must pass absolute URLs)."""
    s = get_settings()
    return {
        "gateway": s.gateway_url,
        "ingest": s.ingest_url,
        "registry": s.registry_url,
        "graph": s.graph_url,
        "rules": s.rules_url,
        "agent": s.agent_url,
        "vault": s.vault_url,
        "model_server": s.model_server_url,
        "vllm": s.vllm_url,
        "mineru": s.mineru_url,
        "deepseek": s.deepseek_base_url,
    }.get(name, "")


def _raise_on_transient_status(response: httpx.Response) -> None:
    """Response event hook: 5xx and 429 are retryable, everything else is the caller's business."""
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientError(
            f"{response.request.method} {response.request.url} returned {response.status_code}"
        )


def _make_request_hook(internal: bool) -> Callable[[httpx.Request], None]:
    """Build the request event hook: propagate the trace id, and the principal on internal hops."""

    def hook(request: httpx.Request) -> None:
        tid = trace_id_var.get()
        if tid and REQUEST_ID_HEADER not in request.headers:
            request.headers[REQUEST_ID_HEADER] = tid
        bound = principal_header_var.get()
        principal = bound() if callable(bound) else bound
        if internal and principal and PRINCIPAL_HEADER not in request.headers:
            request.headers[PRINCIPAL_HEADER] = principal

    return hook


class _DependencyClient(httpx.Client):
    """httpx.Client that turns transport failures into `TransientError`."""

    dependency: str = ""

    def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        auth: Any = httpx.USE_CLIENT_DEFAULT,
        follow_redirects: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> httpx.Response:
        try:
            return super().send(request, stream=stream, auth=auth, follow_redirects=follow_redirects)
        except httpx.TransportError as exc:
            raise TransientError(f"{self.dependency or 'dependency'}: {type(exc).__name__} {exc}") from exc


def client(name: str, base_url: str = "", read_timeout_s: float | None = None) -> httpx.Client:
    """Outbound HTTP client for dependency `name` (a BREAKER_NAMES entry or internal service name):
    timeouts from settings, propagates X-Request-ID, for internal services adds service token + principal headers,
    maps connect errors / 5xx / 429 to TransientError. Worker-owned (task common-resilience)."""
    settings = get_settings()
    read_timeout = read_timeout_s
    if read_timeout is None:
        read_timeout = EXCHANGE_READ_TIMEOUT_S if name in EXCHANGE_NAMES else settings.http_read_timeout_s
    headers: dict[str, str] = {}
    if name in INTERNAL_SERVICE_NAMES or name in TOKEN_ONLY_SERVICE_NAMES:
        token = settings.service_token.get_secret_value()
        if token:
            headers[SERVICE_TOKEN_HEADER] = token

    http = _DependencyClient(
        base_url=base_url or _service_base_url(name),
        timeout=httpx.Timeout(
            read_timeout,
            connect=settings.http_connect_timeout_s,
            write=read_timeout,
            pool=settings.http_connect_timeout_s,
        ),
        headers=headers,
        event_hooks={
            "request": [_make_request_hook(name in INTERNAL_SERVICE_NAMES)],
            "response": [_raise_on_transient_status],
        },
    )
    http.dependency = name
    return http
