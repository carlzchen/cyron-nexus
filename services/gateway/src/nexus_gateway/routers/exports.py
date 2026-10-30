"""Underwriting working-paper exports (contracts/openapi.yaml tags: exports).

Writes are owned by the agent service (`POST /internal/agent/projects/{id}/exports`); the gateway creates the
``exports`` row, enforces REVIEW_INCOMPLETE/OPEN_FLAGS_REMAIN, applies the four-eyes rule and signs the zip.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from nexus_common import storage
from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import (
    DdTemplate,
    Export,
    ExportItem,
    Flag,
    Project,
    ProjectMember,
    Review,
)
from nexus_contracts.generated.api import Export as ExportOut
from nexus_contracts.generated.api import (
    ExportCreate,
    ExportItemPreview,
    ExportItemStatus,
    ExportManifest,
    ExportManifestEntry,
    ExportPage,
    ExportStatus,
    ReasonBody,
)
from nexus_contracts.generated.api import ExportItem as ExportItemOut
from nexus_gateway.authz import authorize
from nexus_gateway.deps import RequestIdJSONResponse, gateway_principal, validate_request_id
from nexus_gateway.export_preview import MAX_ARCHIVE, preview_item
from nexus_gateway.middleware import (
    authorize_project,
    call_internal,
    load_project_checked,
    rate_limit,
    write_audit,
)

router = APIRouter(
    tags=["exports"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)

DOWNLOAD_TTL = timedelta(seconds=60)
#: A build task that dies without writing a status leaves the row ``building`` forever. The task
#: contract allows 3600 s, so expire after 3600 s + 5 min of slack (checked lazily on read/create).
BUILD_STALE_AFTER = timedelta(minutes=65)
ExportStatusName = Literal["pending", "building", "awaiting_approval", "approved", "failed"]
ExportItemStatusName = Literal["generated", "manual_required", "not_applicable", "failed"]
_READY_STATUSES = frozenset({"awaiting_approval", "approved"})


def _is_stale_build(status: str, updated_at: datetime, *, now: datetime | None = None) -> bool:
    """True when a ``building`` export outlived the build task budget (watchdog predicate)."""
    return status == "building" and updated_at < (now or datetime.now(UTC)) - BUILD_STALE_AFTER


def _expire_stale_builds(session: Any, org_id: uuid.UUID) -> int:
    """Fail stale builds so the UI cannot poll a dead task forever; returns how many were expired."""
    cutoff = datetime.now(UTC) - BUILD_STALE_AFTER
    rows = list(
        session.execute(
            select(Export).where(
                Export.org_id == org_id,
                Export.status == "building",
                Export.updated_at < cutoff,
                Export.is_deleted == 0,
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        row.status = "failed"
        row.error = "BUILD_TIMEOUT"
        row.updated_by = "svc:watchdog"
    if rows:
        session.flush()
    return len(rows)


def _actor(principal: Principal) -> str:
    return principal.actor or f"user:{principal.user_id or principal.org_id}"


def _template(session: Any, template_id: uuid.UUID, principal: Principal) -> DdTemplate:
    row = session.get(DdTemplate, template_id)
    visible = (
        row is not None and row.is_deleted == 0 and (row.org_id is None or row.org_id == principal.org_id)
    )
    if not visible or row is None or row.status != "validated":
        raise NexusError("TEMPLATE_NOT_FOUND", "template not found")
    return row


def _load_export(session: Any, project: Project, export_id: uuid.UUID) -> Export:
    row = session.execute(
        select(Export).where(
            Export.id == export_id,
            Export.project_id == project.id,
            Export.org_id == project.org_id,
            Export.is_deleted == 0,
        )
    ).scalar_one_or_none()
    if row is None:
        raise NexusError("EXPORT_NOT_FOUND", "export not found")
    return row


def _export_model(session: Any, row: Export) -> ExportOut:
    template = session.get(DdTemplate, row.template_id)
    return ExportOut(
        id=row.id,
        project_id=row.project_id,
        template_id=row.template_id,
        template_code=template.code if template is not None else "",
        template_version=row.template_version,
        status=ExportStatus(root=cast(ExportStatusName, row.status)),
        degraded_level=int(row.degraded_level),
        item_counts=row.item_counts or None,
        manifest_sha256=row.manifest_sha256,
        error=row.error,
        approved_by=row.approved_by,
        approved_at=row.approved_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _assert_review_complete(session: Any, project_id: uuid.UUID) -> None:
    complete = session.execute(
        select(Review.id)
        .where(
            Review.project_id == project_id,
            Review.target_type == "project",
            Review.decision == "complete_review",
        )
        .limit(1)
    ).scalar_one_or_none()
    if complete is None:
        raise NexusError("REVIEW_INCOMPLETE", "the project review is not complete")


def _assert_no_open_hit_flags(session: Any, project_id: uuid.UUID) -> None:
    open_hits = int(
        session.execute(
            select(func.count())
            .select_from(Flag)
            .where(
                Flag.project_id == project_id,
                Flag.is_deleted == 0,
                Flag.review_status == "open",
                Flag.outcome == "hit",
            )
        ).scalar_one()
    )
    if open_hits:
        raise NexusError("OPEN_FLAGS_REMAIN", f"{open_hits} open hit flags remain")


def _assert_export_approver(
    principal: Principal,
    project: Project,
    *,
    is_analyst_member: bool,
) -> None:
    """P4 four-eyes: reviewer role + reviewer list (done by ``authorize``), and not creator/analyst."""
    authorize_project(principal, "review", project)
    if is_analyst_member or project.created_by == _actor(principal):
        raise NexusError(
            "SELF_REVIEW_FORBIDDEN",
            "a project creator or analyst cannot approve the export of the same project",
        )


@router.get(
    "/projects/{project_id}/exports",
    response_model=ExportPage,
    response_class=RequestIdJSONResponse,
    operation_id="listExports",
)
def list_exports(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ExportPage:
    project = load_project_checked(project_id, current, "read")
    with session_scope(current.org_id) as session:
        _expire_stale_builds(session, current.org_id)
        rows = list(
            session.execute(
                select(Export)
                .where(
                    Export.project_id == project.id,
                    Export.org_id == current.org_id,
                    Export.is_deleted == 0,
                )
                .order_by(Export.created_at.desc(), Export.id)
            )
            .scalars()
            .all()
        )
        items = [_export_model(session, row) for row in rows]
    return ExportPage(items=items, page=1, size=len(items) or 20, total=len(items))


@router.post(
    "/projects/{project_id}/exports",
    response_model=ExportOut,
    status_code=202,
    response_class=RequestIdJSONResponse,
    operation_id="createExport",
)
def create_export(
    project_id: uuid.UUID,
    body: ExportCreate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ExportOut:
    project = load_project_checked(project_id, current, "run")
    actor = _actor(current)

    with session_scope(current.org_id) as session:
        _expire_stale_builds(session, current.org_id)
        template = _template(session, body.template_id, current)
        _assert_review_complete(session, project.id)
        _assert_no_open_hit_flags(session, project.id)

        row = Export(
            org_id=current.org_id,
            project_id=project.id,
            template_id=template.id,
            status="pending",
            degraded_level=int(project.degraded_level),
            created_by=actor,
            updated_by=actor,
        )
        session.add(row)
        session.flush()
        session.refresh(row)
        project_row = session.get(Project, project.id)
        if project_row is not None:
            project_row.template_id = template.id
            project_row.updated_by = actor
        export_id = row.id
        result = _export_model(session, row)
    write_audit(current, "export.create", "export", export_id, template_id=str(body.template_id))

    try:
        call_internal(
            current,
            "agent",
            "POST",
            f"/internal/agent/projects/{project.id}/exports",
            payload={"export_id": str(export_id), "template_id": str(body.template_id)},
        )
    except NexusError:
        with session_scope(current.org_id) as session:
            failed = session.get(Export, export_id)
            if failed is not None:
                failed.status = "failed"
                failed.error = "agent build request failed"
                failed.updated_by = actor
        raise

    with session_scope(current.org_id) as session:
        fetched = session.get(Export, export_id)
        if fetched is None:  # pragma: no cover - just committed
            raise NexusError("EXPORT_NOT_FOUND", "export not found")
        # The row stays ``pending``: the draft task claims it (and flips it to building itself).
        # Setting building here made the task's own status guard reject the build as a duplicate.
        result = _export_model(session, fetched)
    return result


@router.get(
    "/projects/{project_id}/exports/{export_id}",
    response_model=ExportOut,
    response_class=RequestIdJSONResponse,
    operation_id="getExport",
)
def get_export(
    project_id: uuid.UUID,
    export_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ExportOut:
    project = load_project_checked(project_id, current, "read")
    with session_scope(current.org_id) as session:
        _expire_stale_builds(session, current.org_id)
        row = _load_export(session, project, export_id)
        return _export_model(session, row)


@router.post(
    "/projects/{project_id}/exports/{export_id}:approve",
    response_model=ExportOut,
    response_class=RequestIdJSONResponse,
    operation_id="approveExport",
)
def approve_export(
    project_id: uuid.UUID,
    export_id: uuid.UUID,
    body: ReasonBody,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ExportOut:
    project = load_project_checked(project_id, current, "read")
    actor = _actor(current)
    if current.user_id is None:
        raise NexusError("UNAUTHORIZED", "user principal required")

    with session_scope(current.org_id) as session:
        analyst_member = (
            session.execute(
                select(ProjectMember.id)
                .where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == current.user_id,
                    ProjectMember.member_role == "analyst",
                    ProjectMember.is_deleted == 0,
                )
                .limit(1)
            ).scalar_one_or_none()
            is not None
        )
        _assert_export_approver(current, project, is_analyst_member=analyst_member)

        row = _load_export(session, project, export_id)
        if row.status not in _READY_STATUSES:
            raise NexusError("EXPORT_NOT_READY", f"export is {row.status}")
        row.status = "approved"
        row.approved_by = current.user_id
        row.approved_at = datetime.now(UTC)
        row.updated_by = actor
        session.add(
            Review(
                org_id=current.org_id,
                project_id=project.id,
                target_type="export",
                target_id=row.id,
                decision="approve_export",
                reason=body.reason,
                reviewer_id=current.user_id,
                created_by=actor,
            )
        )
        session.flush()
        session.refresh(row)
        result = _export_model(session, row)
    write_audit(current, "export.approve", "export", export_id, reason=body.reason)
    return result


@router.get(
    "/projects/{project_id}/exports/{export_id}/manifest",
    response_model=ExportManifest,
    response_class=RequestIdJSONResponse,
    operation_id="getExportManifest",
)
def get_export_manifest(
    project_id: uuid.UUID,
    export_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ExportManifest:
    project = load_project_checked(project_id, current, "read")
    with session_scope(current.org_id) as session:
        row = _load_export(session, project, export_id)
        if row.status not in _READY_STATUSES or not row.object_key or not row.manifest_sha256:
            raise NexusError("EXPORT_NOT_READY", "export is not ready")
        template = session.get(DdTemplate, row.template_id)
        manifest_raw = row.manifest
        manifest: dict[str, Any] = manifest_raw if isinstance(manifest_raw, dict) else {}
        items = list(
            session.execute(
                select(ExportItem)
                .where(ExportItem.export_id == row.id, ExportItem.is_deleted == 0)
                .order_by(ExportItem.sort_order, ExportItem.id)
            )
            .scalars()
            .all()
        )
        item_models = [
            ExportItemOut(
                code=item.code,
                title=item.title,
                status=ExportItemStatus(root=cast(ExportItemStatusName, item.status)),
                reason=item.reason,
                object_key=item.object_key,
                sha256=item.sha256,
                sort_order=int(item.sort_order),
            )
            for item in items
        ]
        files = [
            ExportManifestEntry.model_validate(entry)
            for entry in manifest.get("files", [])
            if isinstance(entry, dict)
        ]
        generated_at = manifest.get("generated_at") or row.updated_at
        download_url = None
        if row.status == "approved":
            try:
                authorize(current, "export_approve", project)
            except NexusError as exc:
                if exc.code not in {"FORBIDDEN", "PROJECT_NOT_FOUND", "SELF_REVIEW_FORBIDDEN"}:
                    raise
            else:
                download_url = storage.presigned_get(
                    storage.exports_bucket(current.org_id), row.object_key, ttl=DOWNLOAD_TTL
                )
        model = ExportManifest(
            manifest_sha256=row.manifest_sha256,
            generated_at=generated_at,
            template_code=str(manifest.get("template_code") or (template.code if template else "")),
            template_version=int(
                manifest.get("template_version")
                or row.template_version
                or (template.version if template else 1)
            ),
            rule_set_versions={
                str(key): str(value) for key, value in (manifest.get("rule_set_versions") or {}).items()
            },
            degraded_level=int(row.degraded_level),
            items=item_models,
            files=files,
            download_url=download_url,
        )
    if download_url is not None:
        write_audit(current, "export.manifest.presign", "export", export_id)
    return model


@router.get(
    "/projects/{project_id}/exports/{export_id}/items/{code}/preview",
    response_model=ExportItemPreview,
    response_class=RequestIdJSONResponse,
    operation_id="previewExportItem",
)
def preview_export_item(
    project_id: uuid.UUID,
    export_id: uuid.UUID,
    code: str,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> ExportItemPreview:
    project = load_project_checked(project_id, current, "read")
    authorize_project(current, "export_approve", project, target_type="export", target_id=export_id)
    with session_scope(current.org_id) as session:
        export = _load_export(session, project, export_id)
        if export.status not in _READY_STATUSES or not export.object_key:
            raise NexusError("EXPORT_NOT_READY", "export is not ready")
        item = session.execute(
            select(ExportItem).where(
                ExportItem.export_id == export.id,
                ExportItem.org_id == current.org_id,
                ExportItem.code == code,
                ExportItem.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if item is None or item.status != "generated" or not item.object_key or not item.sha256:
            raise NexusError("VALIDATION_ERROR", "generated export item is unavailable")
        key, title, digest, archive_key = item.object_key, item.title, item.sha256, export.object_key
    try:
        archive = storage.get_object_bounded(storage.exports_bucket(current.org_id), archive_key, MAX_ARCHIVE)
    except ValueError as exc:
        raise NexusError("VALIDATION_ERROR", "export archive too large to preview") from exc
    text, truncated, images_omitted = preview_item(archive, key, digest)
    write_audit(current, "export.item.preview", "export", export_id, item_code=code)
    return ExportItemPreview(
        code=code, title=title, text=text, truncated=truncated, images_omitted=images_omitted
    )


__all__ = ["router"]
