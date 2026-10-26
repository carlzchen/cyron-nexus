"""Organisation settings and the read-only audit log (contracts/openapi.yaml tags: org)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import AuditLog, ConfigChange, OrgSetting
from nexus_contracts.generated.api import AuditLog as AuditLogOut
from nexus_contracts.generated.api import AuditLogPage, OrgSettings, OrgSettingsUpdate
from nexus_gateway.deps import RequestIdJSONResponse, gateway_principal, validate_request_id
from nexus_gateway.middleware import rate_limit, write_audit

router = APIRouter(
    tags=["org"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)

DEFAULT_RETENTION_DAYS = 365


def _actor(principal: Principal) -> str:
    return principal.actor or f"user:{principal.user_id or principal.org_id}"


def _require_org_admin(principal: Principal) -> None:
    if not principal.has("org_admin"):
        raise NexusError("FORBIDDEN", "org_admin role required")


def _settings_model(row: OrgSetting | None) -> OrgSettings:
    if row is None:
        return OrgSettings(
            allow_cloud_llm_for_private=False,
            private_retention_days=DEFAULT_RETENTION_DAYS,
            rule_threshold_overrides={},
            updated_at=datetime.now(UTC),
        )
    return OrgSettings(
        allow_cloud_llm_for_private=bool(row.allow_cloud_llm_for_private),
        private_retention_days=int(row.private_retention_days),
        rule_threshold_overrides=dict(row.rule_threshold_overrides or {}),
        updated_at=row.updated_at,
    )


def _audit_model(row: AuditLog) -> AuditLogOut:
    return AuditLogOut(
        id=row.id,
        actor=row.actor,
        action=row.action,
        target_type=row.target_type,
        target_id=row.target_id,
        result=row.result,  # type: ignore[arg-type]
        detail=row.detail or {},
        trace_id=row.trace_id,
        created_at=row.created_at,
    )


@router.get(
    "/org/settings",
    response_model=OrgSettings,
    response_class=RequestIdJSONResponse,
    operation_id="getOrgSettings",
)
def get_org_settings(
    current: Annotated[Principal, Depends(gateway_principal)],
) -> OrgSettings:
    _require_org_admin(current)
    with session_scope(current.org_id) as session:
        row = session.get(OrgSetting, current.org_id)
        return _settings_model(row)


@router.patch(
    "/org/settings",
    response_model=OrgSettings,
    response_class=RequestIdJSONResponse,
    operation_id="updateOrgSettings",
)
def update_org_settings(
    body: OrgSettingsUpdate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> OrgSettings:
    _require_org_admin(current)
    actor = _actor(current)
    reason = body.reason or ""

    with session_scope(current.org_id) as session:
        row = session.get(OrgSetting, current.org_id)
        old_cloud = bool(row.allow_cloud_llm_for_private) if row is not None else False
        if row is None:
            row = OrgSetting(
                org_id=current.org_id,
                allow_cloud_llm_for_private=False,
                private_retention_days=DEFAULT_RETENTION_DAYS,
                rule_threshold_overrides={},
                created_by=actor,
                updated_by=actor,
            )
            session.add(row)

        changed: dict[str, Any] = {}
        if body.allow_cloud_llm_for_private is not None:
            row.allow_cloud_llm_for_private = body.allow_cloud_llm_for_private
            changed["allow_cloud_llm_for_private"] = body.allow_cloud_llm_for_private
        if body.private_retention_days is not None:
            row.private_retention_days = body.private_retention_days
            changed["private_retention_days"] = body.private_retention_days
        if body.rule_threshold_overrides is not None:
            row.rule_threshold_overrides = body.rule_threshold_overrides
            changed["rule_threshold_overrides"] = body.rule_threshold_overrides
        row.updated_by = actor

        if row.allow_cloud_llm_for_private != old_cloud:
            session.add(
                ConfigChange(
                    org_id=current.org_id,
                    key="llm.allow_cloud_llm_for_private",
                    old_value=old_cloud,
                    new_value=bool(row.allow_cloud_llm_for_private),
                    source="api",
                    actor=actor,
                    created_by=actor,
                )
            )
        session.flush()
        session.refresh(row)
        result = _settings_model(row)

    write_audit(
        current,
        "org.settings.update",
        "org_settings",
        current.org_id,
        reason=reason,
        changed=sorted(changed),
    )
    return result


@router.get(
    "/org/audit-logs",
    response_model=AuditLogPage,
    response_class=RequestIdJSONResponse,
    operation_id="listAuditLogs",
)
def list_audit_logs(
    current: Annotated[Principal, Depends(gateway_principal)],
    action: Annotated[str | None, Query(max_length=100)] = None,
    result: Annotated[str | None, Query(pattern="^(ok|denied|error)$")] = None,
    target_type: Annotated[str | None, Query(max_length=100)] = None,
    from_time: Annotated[datetime | None, Query()] = None,
    to_time: Annotated[datetime | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AuditLogPage:
    platform_only = current.has("platform_admin") and not current.has("org_admin")
    if not (current.has("org_admin") or current.has("platform_admin")):
        raise NexusError("FORBIDDEN", "org_admin role required")

    clauses: list[Any] = []
    if platform_only:
        clauses.append(AuditLog.org_id.is_(None))
    else:
        clauses.append(AuditLog.org_id == current.org_id)
    if action is not None:
        clauses.append(AuditLog.action == action)
    if result is not None:
        clauses.append(AuditLog.result == result)
    if target_type is not None:
        clauses.append(AuditLog.target_type == target_type)
    if from_time is not None:
        clauses.append(AuditLog.created_at >= from_time)
    if to_time is not None:
        clauses.append(AuditLog.created_at <= to_time)

    with session_scope(None if platform_only else current.org_id) as session:
        total = int(session.execute(select(func.count()).select_from(AuditLog).where(*clauses)).scalar_one())
        rows = list(
            session.execute(
                select(AuditLog)
                .where(*clauses)
                .order_by(AuditLog.created_at.desc(), AuditLog.id)
                .offset((page - 1) * size)
                .limit(size)
            )
            .scalars()
            .all()
        )
        items = [_audit_model(row) for row in rows]
    return AuditLogPage(items=items, page=page, size=size, total=total)


__all__ = ["router"]
