"""Institution template validation (US-11 AC1).

``POST /internal/agent/templates`` uploads a docx (docxtpl placeholders) plus its mapping YAML.
Every placeholder must be declared by the mapping and every mapped item must have its
placeholders; mismatches are returned as per-placeholder errors and nothing is written to
``dd_templates``.  A valid upload becomes a new ``validated`` version of ``(org_id, code)``.
"""

from __future__ import annotations

import re
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from loguru import logger
from sqlalchemy import func, select

from nexus_agent.templates import GLOBAL_PLACEHOLDERS
from nexus_agent.templates.docx_utils import extract_placeholders
from nexus_agent.templates.mapping import TemplateMappingError, load_mapping
from nexus_common import storage
from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.models import DdTemplate
from nexus_contracts.generated.internal import (
    TemplateDefinitionErrorOut,
    TemplateValidateRequest,
    TemplateValidateResult,
)

TEMPLATE_CODE_RE = re.compile(r"^[a-z0-9_]{2,40}$")


class TemplateRepository(Protocol):
    """Persistence port for template uploads."""

    def next_version(self, org_id: uuid.UUID, code: str) -> int: ...

    def insert(
        self,
        *,
        org_id: uuid.UUID,
        actor: str,
        code: str,
        name: str,
        kind: str,
        docx_object_key: str,
        mapping_yaml: str,
        placeholders: list[str],
        version: int,
        source_filename: str | None,
    ) -> uuid.UUID: ...


def _fetch_template_docx(org_id: uuid.UUID, object_key: str) -> bytes:
    """Templates uploaded for an org live in ``exports-<org_id>`` (resolved by the gateway)."""
    return storage.get_object(storage.exports_bucket(org_id), object_key)


def validate_template(
    req: TemplateValidateRequest,
    *,
    principal: Principal | None = None,
    org_id: uuid.UUID | None = None,
    actor: str = "",
    fetch_docx: Callable[[uuid.UUID, str], bytes] | None = None,
    repository: TemplateRepository | None = None,
) -> TemplateValidateResult:
    """Validate placeholder ↔ mapping alignment; persist only when everything matches."""
    if principal is not None:
        org_id = principal.org_id
        actor = principal.actor
    if org_id is None:
        raise ValueError("validate_template needs a principal or org_id")
    repo = repository or SqlTemplateRepository()
    fetcher = fetch_docx or _fetch_template_docx
    version = repo.next_version(org_id, req.code)
    errors: list[TemplateDefinitionErrorOut] = []

    try:
        docx_bytes = fetcher(org_id, req.docx_object_key)
    except Exception as exc:  # object missing / MinIO down: still a per-placeholder problem
        logger.warning("template {}: could not read {} ({})", req.code, req.docx_object_key, exc)
        return _result(
            template_id=uuid.uuid4(),
            code=req.code,
            version=version,
            placeholders=[],
            errors=[TemplateDefinitionErrorOut(placeholder="<docx>", message=f"无法读取 docx：{exc}")],
        )

    with tempfile.TemporaryDirectory(prefix="nexus-template-validate-") as directory:
        root = Path(directory)
        docx_path = root / "template.docx"
        mapping_path = root / "mapping.yaml"
        docx_path.write_bytes(docx_bytes)
        mapping_path.write_text(req.mapping_yaml, encoding="utf-8")
        try:
            placeholders = extract_placeholders(docx_path)
        except Exception as exc:
            return _result(
                template_id=uuid.uuid4(),
                code=req.code,
                version=version,
                placeholders=[],
                errors=[TemplateDefinitionErrorOut(placeholder="<docx>", message=f"docx 无法解析：{exc}")],
            )

        try:
            mapping = load_mapping(mapping_path)
        except TemplateMappingError as exc:
            return _result(
                template_id=uuid.uuid4(),
                code=req.code,
                version=version,
                placeholders=sorted(placeholders),
                errors=[
                    TemplateDefinitionErrorOut(
                        placeholder="<mapping>",
                        message=f"映射 YAML 不合法：{exc}",
                    )
                ],
            )

        if not TEMPLATE_CODE_RE.match(req.code):
            errors.append(
                TemplateDefinitionErrorOut(
                    placeholder="<code>",
                    message="code 必须匹配 ^[a-z0-9_]{2,40}$",
                )
            )
        if mapping.code != req.code:
            errors.append(
                TemplateDefinitionErrorOut(
                    placeholder="<mapping.code>",
                    message=f"映射 YAML 的 code（{mapping.code}）与上传的 code（{req.code}）不一致",
                )
            )

        expected = set(GLOBAL_PLACEHOLDERS)
        for item in mapping.items:
            expected.update({item.body, item.status_placeholder, item.reason_placeholder})
        for placeholder in sorted(placeholders - expected):
            errors.append(
                TemplateDefinitionErrorOut(
                    placeholder=placeholder,
                    message="docx 中的占位符未在映射 YAML 的 items 中定义",
                )
            )
        for placeholder in sorted(expected - placeholders):
            errors.append(
                TemplateDefinitionErrorOut(
                    placeholder=placeholder,
                    message="映射 YAML 要求该占位符，但 docx 中找不到",
                )
            )

    if errors:
        return _result(
            template_id=uuid.uuid4(),
            code=req.code,
            version=version,
            placeholders=sorted(placeholders),
            errors=errors,
        )

    template_id = repo.insert(
        org_id=org_id,
        actor=actor,
        code=req.code,
        name=req.name,
        kind=req.kind or "custom",
        docx_object_key=req.docx_object_key,
        mapping_yaml=req.mapping_yaml,
        placeholders=sorted(placeholders),
        version=version,
        source_filename=req.source_filename,
    )
    return _result(
        template_id=template_id,
        code=req.code,
        version=version,
        placeholders=sorted(placeholders),
        errors=[],
    )


def _result(
    *,
    template_id: uuid.UUID,
    code: str,
    version: int,
    placeholders: list[str],
    errors: list[TemplateDefinitionErrorOut],
) -> TemplateValidateResult:
    return TemplateValidateResult(
        template_id=template_id,
        code=code,
        version=version,
        ok=not errors,
        errors=errors,
        placeholders=placeholders,
    )


class SqlTemplateRepository:
    """Default ``dd_templates`` adapter (versions are per org + code)."""

    def next_version(self, org_id: uuid.UUID, code: str) -> int:
        with session_scope(org_id) as session:
            current = session.execute(
                select(func.max(DdTemplate.version)).where(
                    DdTemplate.org_id == org_id,
                    DdTemplate.code == code,
                    DdTemplate.is_deleted == 0,
                )
            ).scalar_one_or_none()
        return int(current or 0) + 1

    def insert(
        self,
        *,
        org_id: uuid.UUID,
        actor: str,
        code: str,
        name: str,
        kind: str,
        docx_object_key: str,
        mapping_yaml: str,
        placeholders: list[str],
        version: int,
        source_filename: str | None,
    ) -> uuid.UUID:
        with session_scope(org_id) as session:
            row = DdTemplate(
                org_id=org_id,
                code=code,
                kind=kind,
                name=name,
                version=version,
                docx_object_key=docx_object_key,
                mapping_yaml=mapping_yaml,
                validation={"ok": True, "errors": []},
                placeholders=list(placeholders),
                status="validated",
                source_filename=source_filename,
                created_by=actor,
                updated_by=actor,
            )
            session.add(row)
            session.flush()
            return row.id


__all__: list[str] = [
    "SqlTemplateRepository",
    "TemplateRepository",
    "validate_template",
]
