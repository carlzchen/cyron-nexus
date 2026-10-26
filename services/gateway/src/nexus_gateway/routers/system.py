"""Degrade switch, model registry/routes and fault injection (contracts/openapi.yaml tags: system)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Query
from redis.exceptions import RedisError
from sqlalchemy import func, select

from nexus_common import degrade
from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import (
    ConfigChange,
    DegradeEvent,
    FaultInjection,
    ModelRoute,
    ModelVersion,
)
from nexus_common.resilience import breaker
from nexus_common.resilience._redis import redis_client
from nexus_contracts import BREAKER_NAMES
from nexus_contracts.generated.api import (
    DegradeEvent as DegradeEventOut,
)
from nexus_contracts.generated.api import (
    DegradeState,
    DegradeStateUpdate,
    FaultInjectionCreate,
    ModelRoutePage,
    ModelRouteUpdate,
    ModelVersionCreate,
    ModelVersionKind,
    ModelVersionPage,
)
from nexus_contracts.generated.api import (
    FaultInjection as FaultInjectionOut,
)
from nexus_contracts.generated.api import (
    ModelRoute as ModelRouteOut,
)
from nexus_contracts.generated.api import (
    ModelVersion as ModelVersionOut,
)
from nexus_gateway.deps import RequestIdJSONResponse, gateway_principal, validate_request_id
from nexus_gateway.middleware import rate_limit, write_audit

router = APIRouter(
    tags=["system"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)

ModelVersionKindName = Literal["base_chat", "lora_adapter", "embedding", "reranker"]
_BREAKER_STATES = {"closed": "closed", "open": "open", "half_open": "half_open", "half-open": "half_open"}


def _actor(principal: Principal) -> str:
    return principal.actor or f"user:{principal.user_id or principal.org_id}"


def _require_platform_admin(principal: Principal) -> None:
    if not principal.has("platform_admin"):
        raise NexusError("FORBIDDEN", "platform_admin role required")


def _require_admin(principal: Principal) -> None:
    if not (principal.has("platform_admin") or principal.has("org_admin")):
        raise NexusError("FORBIDDEN", "org_admin or platform_admin role required")


def _level(key: str) -> int:
    try:
        raw = redis_client().get(key)
    except RedisError:
        return 0
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):  # pragma: no cover - corrupted key
        return 0


def _breaker_states() -> dict[str, str]:
    states: dict[str, str] = {}
    for name in BREAKER_NAMES:
        try:
            raw = str(breaker(name).current_state).lower()
        except Exception:  # pragma: no cover - only when Redis/pybreaker is unavailable
            raw = "closed"
        states[name] = _BREAKER_STATES.get(raw, "closed")
    return states


def _state_model(principal: Principal) -> DegradeState:
    global_level = _level(degrade.GLOBAL_LEVEL_KEY)
    org_level = _level(degrade.ORG_LEVEL_KEY.format(org_id=principal.org_id))
    with session_scope(principal.org_id) as session:
        rows = list(
            session.execute(
                select(DegradeEvent)
                .where((DegradeEvent.org_id.is_(None)) | (DegradeEvent.org_id == principal.org_id))
                .order_by(DegradeEvent.created_at.desc(), DegradeEvent.id)
                .limit(20)
            )
            .scalars()
            .all()
        )
        events = [
            DegradeEventOut(
                level=int(row.level),
                component=row.component,
                reason=row.reason,
                trigger=row.trigger,  # type: ignore[arg-type]
                project_id=row.project_id,
                at=row.created_at,
            )
            for row in rows
        ]
    return DegradeState(
        level=max(global_level, org_level),
        global_level=global_level,
        org_level=org_level,
        breakers=cast(dict[str, Literal["closed", "open", "half_open"]], _breaker_states()),
        events=events,
    )


def _version_model(row: ModelVersion) -> ModelVersionOut:
    return ModelVersionOut(
        id=row.id,
        code=row.code,
        kind=ModelVersionKind(root=cast(ModelVersionKindName, row.kind)),
        provider=row.provider,  # type: ignore[arg-type]
        model_name=row.model_name,
        base_model_code=row.base_model_code,
        adapter_object_key=row.adapter_object_key,
        quantization=row.quantization,
        context_budget_tokens=int(row.context_budget_tokens),
        status=row.status,  # type: ignore[arg-type]
        metrics=row.metrics or {},
        created_at=row.created_at,
    )


def _require_version(session: Any, model_id: uuid.UUID) -> ModelVersion:
    row = session.get(ModelVersion, model_id)
    if row is None or row.is_deleted != 0:
        raise NexusError("MODEL_VERSION_NOT_FOUND", "model version not found")
    return row


def _route_model(session: Any, row: ModelRoute) -> ModelRouteOut:
    primary = _require_version(session, row.primary_model_id)
    fallback = _require_version(session, row.fallback_model_id) if row.fallback_model_id is not None else None
    return ModelRouteOut(
        purpose=row.purpose,  # type: ignore[arg-type]
        data_class=row.data_class,  # type: ignore[arg-type]
        primary=_version_model(primary),
        fallback=_version_model(fallback) if fallback is not None else None,
        updated_at=row.updated_at,
    )


@router.get(
    "/system/degrade",
    response_model=DegradeState,
    response_class=RequestIdJSONResponse,
    operation_id="getDegradeState",
)
def get_degrade_state(
    current: Annotated[Principal, Depends(gateway_principal)],
) -> DegradeState:
    _require_admin(current)
    return _state_model(current)


@router.put(
    "/system/degrade",
    response_model=DegradeState,
    response_class=RequestIdJSONResponse,
    operation_id="setDegradeLevel",
)
def set_degrade_level(
    body: DegradeStateUpdate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> DegradeState:
    _require_admin(current)
    scope = body.scope or "org"
    if scope == "global" and not current.has("platform_admin"):
        raise NexusError("FORBIDDEN", "only platform_admin can set the global level")

    key = (
        degrade.GLOBAL_LEVEL_KEY if scope == "global" else degrade.ORG_LEVEL_KEY.format(org_id=current.org_id)
    )
    old = _level(key)
    try:
        redis_client().set(key, str(int(body.level)))
    except RedisError as exc:  # pragma: no cover - requires Redis to be down
        raise NexusError("UPSTREAM_UNAVAILABLE", "degrade store unavailable") from exc

    reason = body.reason or "manual level change"
    target_org = None if scope == "global" else current.org_id
    actor = _actor(current)
    write_scope = None if scope == "global" else current.org_id
    if body.level > 0:
        degrade.note(body.level, reason)
        with session_scope(write_scope) as session:
            session.add(
                DegradeEvent(
                    org_id=target_org,
                    level=int(body.level),
                    component="manual",
                    reason=reason,
                    trigger="manual",
                    created_by=actor,
                )
            )
    with session_scope(write_scope) as session:
        session.add(
            ConfigChange(
                org_id=target_org,
                key=f"degrade.level.{scope}",
                old_value=old,
                new_value=int(body.level),
                source="api",
                actor=actor,
                created_by=actor,
            )
        )
    write_audit(
        current,
        "system.degrade.set",
        "degrade_level",
        current.org_id,
        scope=scope,
        level=body.level,
        reason=reason,
    )
    return _state_model(current)


@router.get(
    "/system/models",
    response_model=ModelVersionPage,
    response_class=RequestIdJSONResponse,
    operation_id="listModelVersions",
)
def list_model_versions(
    current: Annotated[Principal, Depends(gateway_principal)],
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ModelVersionPage:
    with session_scope(current.org_id) as session:
        total = int(
            session.execute(
                select(func.count()).select_from(ModelVersion).where(ModelVersion.is_deleted == 0)
            ).scalar_one()
        )
        rows = list(
            session.execute(
                select(ModelVersion)
                .where(ModelVersion.is_deleted == 0)
                .order_by(ModelVersion.created_at.desc(), ModelVersion.id)
                .offset((page - 1) * size)
                .limit(size)
            )
            .scalars()
            .all()
        )
        items = [_version_model(row) for row in rows]
    return ModelVersionPage(items=items, page=page, size=size, total=total)


@router.post(
    "/system/models",
    response_model=ModelVersionOut,
    status_code=201,
    response_class=RequestIdJSONResponse,
    operation_id="registerModelVersion",
)
def register_model_version(
    body: ModelVersionCreate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ModelVersionOut:
    _require_platform_admin(current)
    if body.kind.root == "lora_adapter" and not (body.base_model_code and body.adapter_object_key):
        raise NexusError(
            "VALIDATION_ERROR",
            "a lora_adapter requires base_model_code and adapter_object_key",
        )
    actor = _actor(current)
    with session_scope(current.org_id) as session:
        row = ModelVersion(
            code=body.code,
            kind=body.kind.root,
            provider=body.provider,
            model_name=body.model_name,
            base_model_code=body.base_model_code,
            adapter_object_key=body.adapter_object_key,
            quantization=body.quantization,
            context_budget_tokens=body.context_budget_tokens or 12000,
            metrics=body.metrics or {},
            created_by=actor,
            updated_by=actor,
        )
        session.add(row)
        session.flush()
        session.refresh(row)
        model = _version_model(row)
    write_audit(current, "system.model.register", "model_version", model.id, code=body.code)
    return model


@router.get(
    "/system/model-routes",
    response_model=ModelRoutePage,
    response_class=RequestIdJSONResponse,
    operation_id="listModelRoutes",
)
def list_model_routes(
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ModelRoutePage:
    with session_scope(current.org_id) as session:
        rows = list(
            session.execute(
                select(ModelRoute)
                .where(ModelRoute.is_deleted == 0)
                .order_by(ModelRoute.purpose, ModelRoute.data_class)
            )
            .scalars()
            .all()
        )
        items = [_route_model(session, row) for row in rows]
    return ModelRoutePage(items=items)


@router.put(
    "/system/model-routes",
    response_model=ModelRouteOut,
    response_class=RequestIdJSONResponse,
    operation_id="setModelRoute",
)
def set_model_route(
    body: ModelRouteUpdate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ModelRouteOut:
    _require_admin(current)
    actor = _actor(current)
    with session_scope(current.org_id) as session:
        primary = _require_version(session, body.primary_model_id)
        fallback = (
            _require_version(session, body.fallback_model_id) if body.fallback_model_id is not None else None
        )
        if body.data_class == "private" and primary.provider != "vllm":
            raise NexusError(
                "VALIDATION_ERROR",
                "private data can only be routed to the local vllm model",
            )
        if fallback is not None and body.data_class == "private" and fallback.provider != "vllm":
            raise NexusError(
                "VALIDATION_ERROR",
                "the fallback for private data must also be a local vllm model",
            )
        row = session.execute(
            select(ModelRoute).where(
                ModelRoute.purpose == body.purpose,
                ModelRoute.data_class == body.data_class,
                ModelRoute.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if row is None:
            row = ModelRoute(
                purpose=body.purpose,
                data_class=body.data_class,
                primary_model_id=primary.id,
                fallback_model_id=fallback.id if fallback else None,
                created_by=actor,
                updated_by=actor,
            )
            session.add(row)
        else:
            row.primary_model_id = primary.id
            row.fallback_model_id = fallback.id if fallback else None
            row.updated_by = actor
        session.flush()
        session.refresh(row)
        model = _route_model(session, row)
    write_audit(
        current,
        "system.model_route.set",
        "model_route",
        None,
        purpose=body.purpose,
        data_class=body.data_class,
    )
    return model


@router.post(
    "/system/fault-injections",
    response_model=FaultInjectionOut,
    status_code=201,
    response_class=RequestIdJSONResponse,
    operation_id="createFaultInjection",
)
def create_fault_injection(
    body: FaultInjectionCreate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> FaultInjectionOut:
    _require_platform_admin(current)
    actor = _actor(current)
    org_id = body.org_id
    active_until = datetime.now(UTC) + timedelta(seconds=body.duration_s)
    with session_scope(org_id) as session:
        row = FaultInjection(
            org_id=org_id,
            component=body.component,
            mode=body.mode,
            params=body.params or {},
            active_until=active_until,
            created_by=actor,
            updated_by=actor,
        )
        session.add(row)
        session.flush()
        session.refresh(row)
        model = FaultInjectionOut(
            id=row.id,
            component=row.component,
            mode=row.mode,  # type: ignore[arg-type]
            params=row.params or {},
            active_until=row.active_until,
            created_at=row.created_at,
        )
    write_audit(
        current,
        "system.fault_injection.create",
        "fault_injection",
        model.id,
        component=body.component,
        mode=body.mode,
        org_id=str(org_id) if org_id else None,
    )
    return model


__all__ = ["router"]
