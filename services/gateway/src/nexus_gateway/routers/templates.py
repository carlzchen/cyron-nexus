"""Organisation document templates (contracts/openapi.yaml tags: templates).

The docx is parsed and validated by the agent service (`POST /internal/agent/templates`); the gateway only
does multipart plumbing, size/type checks, object storage and visibility/role enforcement.
"""

from __future__ import annotations

import re
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select

from nexus_common import storage
from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import DdTemplate
from nexus_contracts.generated.api import (
    Template,
    TemplateDefinitionError,
    TemplateKind,
    TemplatePage,
)
from nexus_gateway.deps import RequestIdJSONResponse, gateway_principal, validate_request_id
from nexus_gateway.middleware import (
    call_internal,
    parse_multipart,
    rate_limit,
    safe_filename,
    write_audit,
)

router = APIRouter(
    tags=["templates"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)

TEMPLATE_MAX_BYTES = 20 * 1024 * 1024
CODE_RE = re.compile(r"^[a-z0-9_]{2,40}$")
TemplateKindName = Literal[
    "sac_ipo", "cicpa_1323", "kyb_ubo", "generic_dd", "wolfsberg_kyc", "big4_kyc", "custom"
]
_KINDS = frozenset({"sac_ipo", "cicpa_1323", "kyb_ubo", "generic_dd", "wolfsberg_kyc", "big4_kyc", "custom"})


def _require_org_admin(principal: Principal) -> None:
    if not principal.has("org_admin"):
        raise NexusError("FORBIDDEN", "org_admin role required")


def _visible(row: DdTemplate, principal: Principal) -> bool:
    return row.is_deleted == 0 and (row.org_id is None or row.org_id == principal.org_id)


def _template_model(row: DdTemplate, errors: list[TemplateDefinitionError] | None = None) -> Template:
    return Template(
        id=row.id,
        code=row.code,
        kind=TemplateKind(root=row.kind),  # type: ignore[arg-type]
        name=row.name,
        version=int(row.version),
        is_builtin=row.org_id is None,
        status=row.status,  # type: ignore[arg-type]
        placeholders=list(row.placeholders or []),
        errors=errors,
        created_at=row.created_at,
    )


def _load_visible(session: Any, template_id: uuid.UUID, principal: Principal) -> DdTemplate:
    row = session.get(DdTemplate, template_id)
    if row is None or not _visible(row, principal):
        raise NexusError("TEMPLATE_NOT_FOUND", "template not found")
    return row


@router.get(
    "/templates",
    response_model=TemplatePage,
    response_class=RequestIdJSONResponse,
    operation_id="listTemplates",
)
def list_templates(
    current: Annotated[Principal, Depends(gateway_principal)],
    kind: Annotated[TemplateKindName | None, Query()] = None,
) -> TemplatePage:
    with session_scope(current.org_id) as session:
        templates = list(
            session.execute(
                select(DdTemplate)
                .where(
                    DdTemplate.is_deleted == 0,
                    (DdTemplate.org_id.is_(None)) | (DdTemplate.org_id == current.org_id),
                )
                .order_by(DdTemplate.org_id.asc().nulls_first(), DdTemplate.code, DdTemplate.version)
            )
            .scalars()
            .all()
        )
    if kind is not None:
        templates = [row for row in templates if row.kind == kind]
    items = [_template_model(row) for row in templates]
    return TemplatePage(items=items, page=1, size=len(items) or 20, total=len(items))


@router.post(
    "/templates",
    response_model=Template,
    status_code=201,
    response_class=RequestIdJSONResponse,
    operation_id="uploadTemplate",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": {"$ref": "#/components/schemas/TemplateUpload"}}},
        }
    },
)
async def upload_template(
    request: Request,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> Template:
    _require_org_admin(current)
    fields, files = parse_multipart(await request.body(), request.headers.get("content-type", ""))
    upload = next(
        (part for part in files if part.filename is not None and part.name == "file"),
        None,
    )
    if upload is None:
        raise NexusError("VALIDATION_ERROR", "file is required")
    mapping = fields.get("mapping", "")
    code = fields.get("code", "")
    name = fields.get("name", "")
    kind = fields.get("kind", "custom")

    if not CODE_RE.fullmatch(code or ""):
        raise NexusError("VALIDATION_ERROR", "code must match ^[a-z0-9_]{2,40}$")
    if not name or len(name) > 200:
        raise NexusError("VALIDATION_ERROR", "name must be 1..200 characters")
    if kind not in _KINDS:
        raise NexusError("VALIDATION_ERROR", "unknown template kind")
    if not (mapping or "").strip():
        raise NexusError("VALIDATION_ERROR", "mapping YAML is required")

    filename = safe_filename(upload.filename or "template.docx")
    if not filename.lower().endswith(".docx"):
        raise NexusError("UNSUPPORTED_FILE_TYPE", "only .docx templates are supported")
    data = upload.data
    if len(data) > TEMPLATE_MAX_BYTES:
        raise NexusError("FILE_TOO_LARGE", "template exceeds the 20 MiB limit")

    bucket = storage.exports_bucket(current.org_id)
    key = f"templates/{uuid.uuid4()}/{filename}"
    storage.put_object(
        bucket, key, data, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )

    result = call_internal(
        current,
        "agent",
        "POST",
        "/internal/agent/templates",
        payload={
            "code": code,
            "name": name,
            "kind": kind,
            "mapping_yaml": mapping,
            "docx_object_key": key,
            "source_filename": filename,
        },
    )
    errors = list(result.get("errors") or []) if isinstance(result, dict) else []
    if not isinstance(result, dict) or not result.get("ok", False) or errors:
        raise NexusError(
            "TEMPLATE_INVALID",
            "template placeholders do not match the mapping",
            errors=errors,
        )

    template_id = uuid.UUID(str(result["template_id"]))
    with session_scope(current.org_id) as session:
        row = session.get(DdTemplate, template_id)
        if row is None or row.org_id != current.org_id:
            # The agent committed the template outside this org; never leak another tenant's row.
            raise NexusError("TEMPLATE_NOT_FOUND", "template not found")
        model = _template_model(row)
    write_audit(
        current,
        "template.upload",
        "dd_template",
        template_id,
        code=code,
        version=model.version,
        filename=filename,
    )
    return model


@router.get(
    "/templates/{template_id}",
    response_model=Template,
    response_class=RequestIdJSONResponse,
    operation_id="getTemplate",
)
def get_template(
    template_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> Template:
    with session_scope(current.org_id) as session:
        row = _load_visible(session, template_id, current)
        return _template_model(row)


@router.delete(
    "/templates/{template_id}",
    status_code=204,
    operation_id="deleteTemplate",
)
def delete_template(
    template_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> Response:
    _require_org_admin(current)
    actor = current.actor or f"user:{current.user_id or current.org_id}"
    with session_scope(current.org_id) as session:
        row = _load_visible(session, template_id, current)
        if row.org_id is None:
            raise NexusError("FORBIDDEN", "built-in templates cannot be deleted")
        row.is_deleted = 1
        row.status = "disabled"
        row.updated_by = actor
    write_audit(current, "template.delete", "dd_template", template_id)
    return Response(status_code=204)


__all__ = ["router"]
