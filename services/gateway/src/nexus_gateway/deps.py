"""Gateway dependencies: project/sub-resource loading, ABAC entry point and inbound rate limiting.

Worker-owned (task gateway-core). Routes never read project-scoped rows directly: they call
:func:`load_project` first and :func:`load_in_project` for every id that appears in the path/query.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Request
from redis.exceptions import RedisError
from sqlalchemy import false, or_, select
from sqlalchemy.orm import joinedload, selectinload
from starlette.background import BackgroundTask
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from nexus_common import resilience
from nexus_common.auth import ROLES, Principal, principal, set_principal_resolver
from nexus_common.context import new_trace_id, trace_id_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import (
    Document,
    Entity,
    EntityCandidate,
    Fact,
    Flag,
    GraphEdge,
    Org,
    PipelineTask,
    Project,
    ProjectDocument,
    ProjectGroup,
    User,
)
from nexus_gateway.authz import Action, authorize

SubresourceKind = Literal["document", "flag", "candidate", "task", "edge", "entity"]


class GatewayPrincipalResolver:
    """Resolve verified dev/OIDC claims into a Principal and mirror the user row.

    ``nexus_common.auth`` exposes ``set_principal_resolver`` for exactly this wiring. Keeping the gateway
    implementation here means the app can be exercised with real bearer tokens without every caller having to
    install a fake resolver.
    """

    def resolve(self, claims: dict[str, Any]) -> Principal:
        sub = str(claims["sub"])
        org_code = str(claims["org_code"])
        roles = frozenset(role for role in claims.get("realm_access", {}).get("roles", []) if role in ROLES)
        claimed_groups = frozenset(claims.get("groups") or [])
        display_name = str(claims.get("name") or claims.get("preferred_username") or sub)[:100]
        email = str(claims.get("email") or f"{sub}@dev.local").lower()

        with session_scope(None) as session:
            org = session.execute(
                select(Org).where(Org.code == org_code, Org.is_deleted == 0)
            ).scalar_one_or_none()
            if org is None:
                raise NexusError("UNAUTHORIZED", "unknown organisation")

        with session_scope(org.id) as session:
            user = session.execute(
                select(User).where(User.keycloak_sub == sub, User.is_deleted == 0)
            ).scalar_one_or_none()
            if user is None:
                user = User(
                    org_id=org.id,
                    keycloak_sub=sub,
                    display_name=display_name,
                    email=email,
                    created_by="svc:gateway",
                    updated_by="svc:gateway",
                )
                session.add(user)
                session.flush()
            else:
                user.display_name = display_name
                user.email = email
                user.updated_by = "svc:gateway"
                session.flush()
            group_codes = frozenset(
                session.execute(
                    select(ProjectGroup.code).where(
                        ProjectGroup.org_id == org.id,
                        ProjectGroup.is_deleted == 0,
                        ProjectGroup.code.in_(claimed_groups),
                    )
                )
                .scalars()
                .all()
            )
            user_id = user.id

        return Principal(
            user_id=user_id,
            org_id=org.id,
            org_code=org.code,
            roles=roles,  # type: ignore[arg-type]
            group_codes=group_codes,
            actor=f"user:{user_id}",
        )


_gateway_resolver = GatewayPrincipalResolver()
set_principal_resolver(_gateway_resolver)


def install_gateway_principal_resolver() -> None:
    """Install the gateway resolver unless a caller (mostly tests) already provided one."""
    import nexus_common.auth as auth_module

    if auth_module._resolver is None:
        set_principal_resolver(_gateway_resolver)


def gateway_principal(request: Request) -> Principal:
    """FastAPI dependency: ensure the gateway resolver is active, then resolve the bearer token."""
    install_gateway_principal_resolver()
    return principal(request)


REQUEST_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
REQUEST_ID_HEADER = "X-Request-ID"

# Inbound limits (architecture.md 4.6). M2 reads these from Nacos; M1 keeps conservative constants.
ORG_RATE_PER_S = 20.0
ORG_BURST = 100
USER_RATE_PER_S = 5.0
USER_BURST = 20
ROUTE_RATE_PER_S = 50.0
ROUTE_BURST = 200

request_id_var: ContextVar[str] = ContextVar("gateway_request_id", default="")


def _valid_request_id(value: str) -> bool:
    return bool(REQUEST_ID_PATTERN.fullmatch(value))


def request_id_for(request: Request) -> str:
    """Return the caller's trace id only when it is a canonical uuid4 hex; otherwise mint a new one."""
    raw = request.headers.get(REQUEST_ID_HEADER, "")
    return raw if _valid_request_id(raw) else new_trace_id()


class RequestIdSanitizer:
    """ASGI wrapper that replaces an invalid inbound X-Request-ID before the shared trace middleware sees it.

    The planner-owned middleware copies the raw header verbatim, so this outer wrapper is the only place that can
    keep both request/response headers and the trace context canonical without editing ``nexus_common``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = list(scope.get("headers", []))
            changed = False
            for index, (name, value) in enumerate(headers):
                if name.lower() != REQUEST_ID_HEADER.lower().encode("ascii"):
                    continue
                raw = value.decode("latin-1")
                if not _valid_request_id(raw):
                    headers[index] = (name, new_trace_id().encode("ascii"))
                    changed = True
            if changed:
                scope = dict(scope)
                scope["headers"] = headers
        await self.app(scope, receive, send)


if not getattr(FastAPI.build_middleware_stack, "_nexus_gateway_request_id_patched", False):
    _original_build_middleware_stack = FastAPI.build_middleware_stack

    def _build_gateway_middleware_stack(self: FastAPI) -> ASGIApp:
        stack = _original_build_middleware_stack(self)
        if getattr(self, "title", "") == "gateway":
            return RequestIdSanitizer(stack)
        return stack

    _build_gateway_middleware_stack._nexus_gateway_request_id_patched = True  # type: ignore[attr-defined]
    FastAPI.build_middleware_stack = _build_gateway_middleware_stack  # type: ignore[assignment]


class _SanitizedHeaders(MutableHeaders):
    """Never echo an attacker-controlled X-Request-ID (review board item 40)."""

    def __setitem__(self, key: str, value: str) -> None:
        if key.lower() == REQUEST_ID_HEADER.lower():
            value = _request_id_value(value)
        super().__setitem__(key, value)

    def append(self, key: str, value: str) -> None:
        if key.lower() == REQUEST_ID_HEADER.lower():
            value = _request_id_value(value)
        super().append(key, value)


def _request_id_value(value: str) -> str:
    if _valid_request_id(str(value)):
        return str(value)
    current = request_id_var.get()
    return current if _valid_request_id(current) else new_trace_id()


class RequestIdJSONResponse(JSONResponse):
    """JSON response that keeps X-Request-ID valid even though the shared middleware copies the raw header."""

    def __init__(
        self,
        content: Any = None,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        background: BackgroundTask | None = None,
    ) -> None:
        # Explicit signature: FastAPI reads the status_code default from it when building /openapi.json.
        super().__init__(content, status_code, headers, media_type, background)
        self.headers[REQUEST_ID_HEADER] = request_id_var.get() or new_trace_id()

    @property
    def headers(self) -> MutableHeaders:  # type: ignore[override]
        return _SanitizedHeaders(raw=self.raw_headers)


def validate_request_id(request: Request) -> str:
    """FastAPI dependency: normalise X-Request-ID into request/response/logging context."""
    rid = request_id_for(request)
    request_id_var.set(rid)
    trace_id_var.set(rid)
    return rid


def load_project(project_id: uuid.UUID, principal: Principal, action: Action = "read") -> Project:
    """Load a project inside the principal's RLS session, then apply ABAC.

    Wrong org, wrong project group, soft-deleted and unknown ids all raise ``PROJECT_NOT_FOUND``.
    """
    try:
        pid = project_id if isinstance(project_id, uuid.UUID) else uuid.UUID(str(project_id))
    except (TypeError, ValueError):
        raise NexusError("PROJECT_NOT_FOUND", "project not found") from None

    with session_scope(principal.org_id) as session:
        stmt = (
            select(Project)
            .options(joinedload(Project.group), selectinload(Project.project_members))
            .where(Project.id == pid)
        )
        project = session.execute(stmt).unique().scalar_one_or_none()
        authorize(principal, action, project)
        assert project is not None  # authorize() rejects None
        return project


def is_project_member(project: Project, principal: Principal) -> bool:
    """Membership is required in addition to project ABAC for private material."""
    return (
        principal.user_id is not None
        and project.org_id == principal.org_id
        and any(
            member.user_id == principal.user_id and member.is_deleted == 0
            for member in project.project_members
        )
    )


def require_project_member(project: Project, principal: Principal) -> None:
    if not is_project_member(project, principal):
        raise NexusError("FORBIDDEN", "private material requires project membership")


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _project_entity_ids(session: Any, project: Project) -> set[uuid.UUID]:
    """Entities that make up this project's subgraph in Postgres.

    The projection mirrors graph-service's source of truth for M1: the issuer, entities referenced by facts
    extracted from the project's documents, and their directly connected graph neighbours.
    """
    ids: set[uuid.UUID] = set()
    if project.issuer_entity_id is not None:
        ids.add(project.issuer_entity_id)

    doc_ids = select(ProjectDocument.document_id).where(
        ProjectDocument.project_id == project.id, ProjectDocument.is_deleted == 0
    )
    fact_rows = session.execute(
        select(Fact.subject_entity_id, Fact.object_entity_id).where(
            Fact.document_id.in_(doc_ids), Fact.is_deleted == 0
        )
    ).all()
    for subject_id, object_id in fact_rows:
        if subject_id is not None:
            ids.add(subject_id)
        if object_id is not None:
            ids.add(object_id)

    if not ids:
        return ids

    edge_rows = session.execute(
        select(GraphEdge.src_entity_id, GraphEdge.dst_entity_id).where(
            GraphEdge.is_deleted == 0,
            or_(GraphEdge.src_entity_id.in_(ids), GraphEdge.dst_entity_id.in_(ids)),
        )
    ).all()
    for src_id, dst_id in edge_rows:
        ids.add(src_id)
        ids.add(dst_id)
    return ids


def _not_found(code: str) -> NexusError:
    return NexusError(code)  # type: ignore[arg-type]


def load_in_project(project: Project, kind: SubresourceKind, id: Any) -> Any:
    """Load a child row and prove it belongs to ``project``.

    A row from another project, another org or a soft-deleted row is indistinguishable from a missing one and
    raises the matching ``*_NOT_FOUND`` error (contracts/openapi.yaml "子资源归属").
    """
    with session_scope(project.org_id) as session:
        row: Any = None
        if kind == "document":
            document_id = _uuid_or_none(id)
            if document_id is None:
                raise _not_found("DOCUMENT_NOT_FOUND")
            allowed = select(ProjectDocument.id).where(
                ProjectDocument.project_id == project.id,
                ProjectDocument.document_id == document_id,
                ProjectDocument.is_deleted == 0,
            )
            row = session.execute(
                select(Document).where(
                    Document.id == document_id,
                    Document.is_deleted == 0,
                    allowed.exists(),
                )
            ).scalar_one_or_none()
            if row is None:
                raise _not_found("DOCUMENT_NOT_FOUND")
            return row

        if kind == "flag":
            flag_id = _uuid_or_none(id)
            row = (
                session.execute(
                    select(Flag).where(
                        Flag.id == flag_id,
                        Flag.project_id == project.id,
                        Flag.is_deleted == 0,
                    )
                ).scalar_one_or_none()
                if flag_id is not None
                else None
            )
            if row is None:
                raise _not_found("FLAG_NOT_FOUND")
            return row

        if kind == "task":
            task_id = _uuid_or_none(id)
            row = (
                session.execute(
                    select(PipelineTask).where(
                        PipelineTask.id == task_id,
                        PipelineTask.project_id == project.id,
                        PipelineTask.is_deleted == 0,
                    )
                ).scalar_one_or_none()
                if task_id is not None
                else None
            )
            if row is None:
                raise _not_found("TASK_NOT_FOUND")
            return row

        entity_ids = _project_entity_ids(session, project)

        if kind == "candidate":
            candidate_id = _uuid_or_none(id)
            row = (
                session.execute(
                    select(EntityCandidate).where(
                        EntityCandidate.id == candidate_id,
                        EntityCandidate.is_deleted == 0,
                        or_(
                            EntityCandidate.entity_a_id.in_(entity_ids),
                            EntityCandidate.entity_b_id.in_(entity_ids),
                        ),
                    )
                ).scalar_one_or_none()
                if candidate_id is not None and entity_ids
                else None
            )
            if row is None:
                raise _not_found("CANDIDATE_NOT_FOUND")
            return row

        if kind == "entity":
            entity_id = _uuid_or_none(id)
            row = (
                session.execute(
                    select(Entity).where(
                        Entity.id == entity_id,
                        Entity.is_deleted == 0,
                        Entity.id.in_(entity_ids),
                    )
                ).scalar_one_or_none()
                if entity_id is not None and entity_ids
                else None
            )
            if row is None:
                raise _not_found("ENTITY_NOT_FOUND")
            return row

        if kind == "edge":
            edge_id = _uuid_or_none(id)
            raw = str(id)
            stmt = select(GraphEdge).where(GraphEdge.is_deleted == 0)
            if edge_id is not None:
                stmt = stmt.where(or_(GraphEdge.id == edge_id, GraphEdge.edge_key == raw))
            else:
                stmt = stmt.where(GraphEdge.edge_key == raw)
            if entity_ids:
                stmt = stmt.where(
                    or_(
                        GraphEdge.src_entity_id.in_(entity_ids),
                        GraphEdge.dst_entity_id.in_(entity_ids),
                    )
                )
            else:
                stmt = stmt.where(false())
            row = session.execute(stmt).scalar_one_or_none()
            if row is None:
                raise _not_found("EDGE_NOT_FOUND")
            return row

    raise ValueError(f"unknown sub-resource kind: {kind!r}")


@dataclass(frozen=True)
class RateLimitState:
    retry_after: int | None = None


def _take(key: str, rate_per_s: float, burst: int) -> int | None:
    try:
        if resilience.rate_limit(key, rate_per_s, burst):
            return None
        return max(1, int(resilience.retry_after_s(key, rate_per_s, burst)))
    except RedisError:
        # Redis is a shared dependency; a transient outage must not take the whole public API down. The
        # readiness check still reports Redis down, and metrics/alerts cover the gap.
        return None


def rate_limited(route_key: str | None = None, *, enforce: bool = True) -> Callable[..., RateLimitState]:
    """Build the inbound rate-limit dependency (per organisation, per user, per route).

    ``enforce=False`` returns the retry delay instead of raising so a route can attach ``Retry-After`` itself;
    the default raises ``RATE_LIMITED`` and is what project routes should use.
    """

    def dependency(
        request: Request, principal: Annotated[Principal, Depends(gateway_principal)]
    ) -> RateLimitState:
        route = route_key or f"{request.method}:{request.url.path}"
        user_key = principal.actor or f"user:{principal.user_id}"
        checks = (
            (f"org:{principal.org_id}", ORG_RATE_PER_S, ORG_BURST),
            (f"user:{principal.org_id}:{user_key}", USER_RATE_PER_S, USER_BURST),
            (f"route:{principal.org_id}:{route}", ROUTE_RATE_PER_S, ROUTE_BURST),
        )
        for key, rate, burst in checks:
            retry_after = _take(key, rate, burst)
            if retry_after is not None:
                if enforce:
                    raise NexusError("RATE_LIMITED", "rate limit exceeded")
                return RateLimitState(retry_after=retry_after)
        return RateLimitState()

    return dependency


def problem_response(
    status: int, code: str, detail: str = "", *, headers: dict[str, str] | None = None
) -> RequestIdJSONResponse:
    """Build an RFC 9457 problem+json response (for dependency-level short-circuits)."""
    body = {
        "type": f"https://nexus.local/errors/{code.lower()}",
        "title": code.replace("_", " ").title(),
        "status": status,
        "code": code,
        "detail": detail,
        "trace_id": trace_id_var.get(),
    }
    return RequestIdJSONResponse(
        body, status_code=status, media_type="application/problem+json", headers=headers
    )


def rate_limited_response(retry_after: int) -> RequestIdJSONResponse:
    return problem_response(
        429,
        "RATE_LIMITED",
        "inbound rate limit exceeded",
        headers={"Retry-After": str(max(1, retry_after))},
    )


__all__ = [
    "GatewayPrincipalResolver",
    "RequestIdJSONResponse",
    "SubresourceKind",
    "gateway_principal",
    "install_gateway_principal_resolver",
    "load_in_project",
    "load_project",
    "problem_response",
    "rate_limited",
    "rate_limited_response",
    "validate_request_id",
]
