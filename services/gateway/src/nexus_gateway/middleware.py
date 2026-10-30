"""Gateway entry middleware: inbound rate limiting, idempotency key, denied-access audit and OPA fail-closed.

Contract: architecture.md 4.6 / 4.2 and contracts/openapi.yaml (`RATE_LIMITED`, `403 FORBIDDEN`,
`404 PROJECT_NOT_FOUND`). The three inbound dimensions are organisation, user and route; a rejected request
must carry ``Retry-After``. The idempotency/trace key is the canonical ``X-Request-ID`` header exposed by
:mod:`nexus_gateway.deps`.

This module is worker-owned by task T59. It deliberately keeps the HTTP plumbing here so every M2–M4 router
uses the same limiter, audit trail and internal-service error mapping.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Request
from loguru import logger
from redis.exceptions import RedisError
from starlette.types import ASGIApp, Receive, Scope, Send

from nexus_common import resilience
from nexus_common.auth import Principal, encode_principal_header
from nexus_common.context import new_trace_id, trace_id_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError, TransientError
from nexus_common.http import client, outbound_principal
from nexus_common.models import AuditLog
from nexus_gateway.authz import Action, authorize
from nexus_gateway.deps import RequestIdJSONResponse, gateway_principal, problem_response

#: Inbound limits (architecture.md 4.6). Kept as module constants so tests and operations can tune them.
ORG_RATE_PER_S = 20.0
ORG_BURST = 100
USER_RATE_PER_S = 5.0
USER_BURST = 20
ROUTE_RATE_PER_S = 50.0
ROUTE_BURST = 200

IDEMPOTENCY_HEADER = "X-Request-ID"

_PROBLEM_KEYS = {"type", "title", "status", "code", "detail", "trace_id"}
_FALLBACK_CODES = {
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "PROJECT_NOT_FOUND",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    502: "UPSTREAM_UNAVAILABLE",
    503: "UPSTREAM_UNAVAILABLE",
}


class RateLimited(Exception):
    """Raised by :func:`rate_limit`; rendered as a problem+json 429 with ``Retry-After``."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("rate limit exceeded")
        self.retry_after = max(1, int(retry_after))


@dataclass(frozen=True)
class LimitState:
    retry_after: int | None = None


def _take(key: str, rate_per_s: float, burst: int) -> int | None:
    """Return the Retry-After delay when the bucket is empty; ``None`` when a token was taken.

    Redis is shared infrastructure. A transient outage degrades to "allow" for the public API (the readiness
    probe still reports Redis down); it never becomes a full outage of the gateway.
    """
    try:
        if resilience.rate_limit(key, rate_per_s, burst):
            return None
        return max(1, int(resilience.retry_after_s(key, rate_per_s, burst)))
    except RedisError:
        logger.warning("rate limit: redis unavailable; allowing request")
        return None


def check_limits(org_key: str, user_key: str, route_key: str) -> LimitState:
    """Check organisation, user and route buckets in that order (the first exhausted one wins)."""
    checks = (
        (org_key, ORG_RATE_PER_S, ORG_BURST),
        (user_key, USER_RATE_PER_S, USER_BURST),
        (route_key, ROUTE_RATE_PER_S, ROUTE_BURST),
    )
    for key, rate, burst in checks:
        retry_after = _take(key, rate, burst)
        if retry_after is not None:
            return LimitState(retry_after=retry_after)
    return LimitState()


def rate_limit(route_key: str | None = None) -> Callable[..., LimitState]:
    """FastAPI dependency: enforce the three inbound dimensions for the authenticated principal.

    Raises :class:`RateLimited` (429 + Retry-After) instead of returning a state object so routes do not need
    bespoke response plumbing. ``route_key`` defaults to ``METHOD:/path``.
    """

    def dependency(
        request: Request,
        principal: Annotated[Principal, Depends(gateway_principal)],
    ) -> LimitState:
        route = route_key or f"{request.method}:{request.url.path}"
        actor = principal.actor or str(principal.user_id or "anonymous")
        state = check_limits(
            f"org:{principal.org_id}",
            f"user:{principal.org_id}:{actor}",
            f"route:{principal.org_id}:{route}",
        )
        if state.retry_after is not None:
            raise RateLimited(state.retry_after)
        return state

    return dependency


def _problem_body(status: int, code: str, detail: str, trace_id: str) -> bytes:
    return json.dumps(
        {
            "type": f"https://nexus.local/errors/{code.lower()}",
            "title": code.replace("_", " ").title(),
            "status": status,
            "code": code,
            "detail": detail,
            "trace_id": trace_id,
        },
        separators=(",", ":"),
    ).encode("utf-8")


class RateLimitMiddleware:
    """ASGI entry limiter for organisation, user and route buckets.

    The limiter runs before routing so a flood never reaches request parsing or the database. Identity comes
    from the verified bearer token without a database round-trip; requests without a usable token are left for
    the authentication dependency to reject. Tests (or an embedding app) may force ``enabled=True`` because
    ``NEXUS_ENV=test`` disables the middleware to keep existing suites independent of Redis.
    """

    def __init__(self, app: ASGIApp, *, enabled: bool | None = None) -> None:
        self.app = app
        if enabled is None:
            from nexus_common.config import get_settings

            enabled = get_settings().env != "test"
        self.enabled = enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.enabled or scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in {"/healthz", "/readyz", "/metrics", "/openapi.json"} or not path.startswith("/api/v1"):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        raw = headers.get(b"authorization", b"").decode("latin-1")
        scheme, _, token = raw.partition(" ")
        if scheme.lower() != "bearer" or not token:
            await self.app(scope, receive, send)
            return

        try:
            from nexus_common.auth import verify_token

            claims = verify_token(token.strip())
        except Exception:
            # Invalid tokens are rejected (with the proper problem document) by the auth dependency.
            await self.app(scope, receive, send)
            return

        org = str(claims.get("org_code") or claims.get("org_id") or "")
        user = str(claims.get("sub") or "")
        method = scope.get("method", "GET")
        rid = headers.get(b"x-request-id", b"").decode("latin-1") or new_trace_id()
        state = check_limits(
            f"org:{org}",
            f"user:{org}:{user}",
            f"route:{org}:{method}:{path}",
        )
        if state.retry_after is None:
            await self.app(scope, receive, send)
            return

        trace_id_var.set(rid)
        body = _problem_body(429, "RATE_LIMITED", "inbound rate limit exceeded", rid)
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/problem+json"),
                    (b"retry-after", str(state.retry_after).encode("ascii")),
                    (b"x-request-id", rid.encode("ascii", "ignore")),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def install_rate_limit_handler(app: FastAPI) -> None:
    """Render :class:`RateLimited` as problem+json 429 with ``Retry-After`` and a valid X-Request-ID."""

    def _handler(_: Request, exc: RateLimited) -> RequestIdJSONResponse:
        return problem_response(
            429,
            "RATE_LIMITED",
            "inbound rate limit exceeded",
            headers={"Retry-After": str(max(1, exc.retry_after))},
        )

    app.add_exception_handler(RateLimited, _handler)  # type: ignore[arg-type]


def idempotency_key(request: Request) -> str:
    """The request/idempotency key: canonical ``X-Request-ID`` (regenerated when malformed)."""
    from nexus_gateway.deps import validate_request_id

    return validate_request_id(request)


def safe_filename(raw: str, *, max_length: int = 200) -> str:
    """Keep only the last path component (POSIX and Windows separators) and truncate to ``max_length``.

    Upload titles come from the client; path traversal and over-long names must never reach the object key or
    the documents row.
    """
    name = raw.replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in {'"', "'", "\x00"}).strip()
    if name in {"", ".", ".."}:
        name = "upload"
    if len(name) > max_length:
        stem, dot, suffix = name.rpartition(".")
        if dot and 0 < len(suffix) <= 10 and len(stem) > max_length - len(suffix) - 1:
            name = f"{stem[: max_length - len(suffix) - 1]}.{suffix}"
        else:
            name = name[:max_length]
    return name


@dataclass(frozen=True)
class MultipartPart:
    """One part of a ``multipart/form-data`` body (text fields and files share this shape)."""

    name: str
    filename: str | None
    content_type: str
    data: bytes


def parse_multipart(body: bytes, content_type: str) -> tuple[dict[str, str], list[MultipartPart]]:
    """Parse ``multipart/form-data`` without the optional ``python-multipart`` dependency.

    FastAPI's Form/File helpers require python-multipart, which is not in ``uv.lock``. The contract only needs
    multipart semantics, so the gateway parses the body with the standard library's email parser and keeps the
    same error shape (``VALIDATION_ERROR`` on malformed bodies / missing files).
    """
    if not content_type.lower().startswith("multipart/form-data"):
        raise NexusError("VALIDATION_ERROR", "multipart/form-data body required")
    envelope = (
        b"Content-Type: "
        + content_type.encode("latin-1", "replace")
        + b"\r\nMIME-Version: 1.0\r\n\r\n"
        + body
    )
    try:
        message = BytesParser(policy=policy.default).parsebytes(envelope)
    except Exception as exc:
        raise NexusError("VALIDATION_ERROR", "invalid multipart body") from exc
    if not message.is_multipart():
        raise NexusError("VALIDATION_ERROR", "invalid multipart body")

    fields: dict[str, str] = {}
    files: list[MultipartPart] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            continue
        raw_payload = part.get_payload(decode=True)
        payload = raw_payload if isinstance(raw_payload, bytes) else b""
        filename = part.get_filename()
        if filename is not None:
            files.append(
                MultipartPart(
                    name=name,
                    filename=str(filename),
                    content_type=part.get_content_type(),
                    data=payload,
                )
            )
        else:
            charset = part.get_content_charset() or "utf-8"
            fields[name] = payload.decode(charset, errors="replace")
    return fields, files


def write_audit(
    principal: Principal,
    action: str,
    target_type: str,
    target_id: uuid.UUID | str | None,
    *,
    result: str = "ok",
    **detail: Any,
) -> None:
    """Best-effort audit row. Audit failure must never change the API result (it is logged instead)."""
    actor = principal.actor or f"user:{principal.user_id or principal.org_id}"
    try:
        with session_scope(principal.org_id) as session:
            session.add(
                AuditLog(
                    org_id=principal.org_id,
                    actor=actor,
                    action=action,
                    target_type=target_type,
                    target_id=str(target_id) if target_id is not None else None,
                    result=result,
                    detail=detail,
                    created_by=actor,
                    trace_id=trace_id_var.get() or None,
                )
            )
    except Exception as exc:  # pragma: no cover - only when the database itself is unavailable
        logger.warning("audit write failed for {} {}: {}", action, target_type, type(exc).__name__)


def audit_denied(
    principal: Principal,
    action: str,
    target_type: str = "project",
    target_id: uuid.UUID | str | None = None,
    *,
    code: str = "PROJECT_NOT_FOUND",
) -> None:
    write_audit(
        principal,
        f"{action}.denied",
        target_type,
        target_id,
        result="denied",
        code=code,
    )


def load_project_checked(project_id: Any, principal: Principal, action: Action = "read") -> Any:
    """``deps.load_project`` plus the AC2 audit trail for cross-org / cross-group denials."""
    from nexus_gateway.deps import load_project

    try:
        return load_project(project_id, principal, action)
    except NexusError as exc:
        audit_denied(principal, action, "project", project_id, code=exc.code)
        raise


def authorize_project(
    principal: Principal,
    action: Action,
    project: Any,
    *,
    target_type: str = "project",
    target_id: Any = None,
) -> None:
    """Authorise a project action and write ``result=denied`` when the decision is negative."""
    try:
        authorize(principal, action, project)
    except NexusError as exc:
        audit_denied(
            principal,
            action,
            target_type,
            target_id if target_id is not None else getattr(project, "id", None),
            code=exc.code,
        )
        raise


def opa_allowed(decision: Callable[[], bool]) -> bool:
    """Return the OPA decision, treating transport/shape failures as deny (fail closed, T50 AC5)."""
    try:
        return bool(decision())
    except Exception as exc:
        logger.warning("OPA decision failed ({}); failing closed", type(exc).__name__)
        return False


def _raise_upstream(response: httpx.Response) -> None:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code = payload.get("code") or _FALLBACK_CODES.get(response.status_code, "INTERNAL_ERROR")
    detail = payload.get("detail") or payload.get("title") or f"upstream returned {response.status_code}"
    extra = {key: value for key, value in payload.items() if key not in _PROBLEM_KEYS}
    raise NexusError(code, str(detail), status=response.status_code, **extra)  # type: ignore[arg-type]


def call_internal(
    principal: Principal,
    service: str,
    method: str,
    path: str,
    *,
    payload: Mapping[str, Any] | None = None,
    params: Mapping[str, Any] | None = None,
    read_timeout_s: float | None = None,
) -> Any:
    """Call an internal service as the caller (contracts/internal.yaml), mapping problems 1:1.

    ``clients.py`` is planner-owned for M2–M4 (task gateway-core); the new routers therefore use this small
    helper instead of growing that module. Errors stay contract-compatible: upstream problem codes/statuses are
    preserved (so e.g. a rules ``MODEL_VERSION_NOT_FOUND`` stays a 404).
    """
    try:
        with client(service, read_timeout_s=read_timeout_s) as http:
            with outbound_principal(encode_principal_header(principal)):
                response = http.request(
                    method,
                    path,
                    json=dict(payload) if payload is not None else None,
                    params=dict(params) if params is not None else None,
                )
    except TransientError as exc:
        raise NexusError("UPSTREAM_UNAVAILABLE", f"{service} unavailable") from exc

    if response.status_code >= 400:
        _raise_upstream(response)
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


__all__ = [
    "IDEMPOTENCY_HEADER",
    "LimitState",
    "MultipartPart",
    "RateLimitMiddleware",
    "RateLimited",
    "audit_denied",
    "authorize_project",
    "call_internal",
    "check_limits",
    "idempotency_key",
    "install_rate_limit_handler",
    "load_project_checked",
    "opa_allowed",
    "parse_multipart",
    "rate_limit",
    "safe_filename",
    "write_audit",
]
