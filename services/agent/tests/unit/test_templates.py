"""Unit tests for institution template validation (T56, US-11 AC1).

The docx comes from an in-memory bytes provider and ``dd_templates`` is a fake repository, so the
tests need neither MinIO nor Postgres.
"""

from __future__ import annotations

import uuid
from io import BytesIO

import pytest
import yaml
from docx import Document
from fastapi.testclient import TestClient

from nexus_agent.routers import templates as templates_router
from nexus_agent.service import templates as templates_service
from nexus_agent.templates import TEMPLATES
from nexus_common.auth import Principal, internal_principal
from nexus_common.http import create_service_app
from nexus_contracts.generated.internal import TemplateValidateRequest

ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DOCX_KEY = "templates/acme_dd.docx"


class FakeTemplateRepository:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def next_version(self, org_id: uuid.UUID, code: str) -> int:
        del org_id
        return sum(1 for row in self.rows if row["code"] == code) + 1

    def insert(self, **kwargs: object) -> uuid.UUID:
        self.rows.append(dict(kwargs))
        return uuid.uuid4()


def _principal() -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        org_id=ORG_ID,
        org_code="ORG",
        roles=frozenset({"org_admin"}),
        actor="svc:gateway",
    )


def _mapping_yaml(code: str = "acme_dd") -> str:
    asset = TEMPLATES["generic_dd"]
    raw = yaml.safe_load(asset.mapping_path.read_text(encoding="utf-8"))
    raw["code"] = code
    raw["name"] = "机构自定义底稿"
    return yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)


def _docx_bytes(extra: str | None = None) -> bytes:
    data = TEMPLATES["generic_dd"].docx_path.read_bytes()
    if extra is None:
        return data
    document = Document(BytesIO(data))
    document.add_paragraph(extra)
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _request(code: str = "acme_dd", docx: bytes | None = None) -> TemplateValidateRequest:
    return TemplateValidateRequest(
        code=code,
        name="机构自定义底稿",
        kind="custom",
        mapping_yaml=_mapping_yaml(code),
        docx_object_key=DOCX_KEY,
        source_filename="acme.docx",
    )


def _validate(
    req: TemplateValidateRequest,
    repository: FakeTemplateRepository,
    docx: bytes | None = None,
):
    return templates_service.validate_template(
        req,
        principal=_principal(),
        fetch_docx=lambda org_id, key: docx if docx is not None else _docx_bytes(),
        repository=repository,
    )


# --------------------------------------------------------------------------- AC5


def test_unmapped_placeholder_errors() -> None:
    repository = FakeTemplateRepository()
    docx = _docx_bytes(extra='{{ item["not_mapped"].body }}')

    result = _validate(_request(), repository, docx=docx)

    assert result.ok is False
    assert repository.rows == []  # AC5: nothing written to dd_templates
    placeholders = {error.placeholder for error in result.errors}
    assert 'item["not_mapped"].body' in placeholders
    assert all(error.message for error in result.errors)


def test_missing_mapped_placeholder_errors() -> None:
    repository = FakeTemplateRepository()
    asset = TEMPLATES["generic_dd"]
    first = asset.items[0]
    document = Document(BytesIO(asset.docx_path.read_bytes()))
    for paragraph in list(document.paragraphs):
        if first.status_placeholder in paragraph.text:
            paragraph.text = "（占位符被删除）"
    buffer = BytesIO()
    document.save(buffer)

    result = _validate(_request(), repository, docx=buffer.getvalue())

    assert result.ok is False
    assert repository.rows == []
    assert first.status_placeholder in {error.placeholder for error in result.errors}


def test_invalid_mapping_reports_error_and_writes_nothing() -> None:
    repository = FakeTemplateRepository()
    req = TemplateValidateRequest(
        code="acme_dd",
        name="坏模板",
        kind="custom",
        mapping_yaml="items: [not valid",
        docx_object_key=DOCX_KEY,
    )

    result = _validate(req, repository)

    assert result.ok is False
    assert repository.rows == []
    assert [error.placeholder for error in result.errors] == ["<mapping>"]


# --------------------------------------------------------------------------- versioning


def test_version_increments() -> None:
    repository = FakeTemplateRepository()
    first = _validate(_request(), repository)
    second = _validate(_request(), repository)

    assert first.ok is True
    assert second.ok is True
    assert first.version == 1
    assert second.version == 2
    assert [row["version"] for row in repository.rows] == [1, 2]
    assert repository.rows[0]["placeholders"]


def test_valid_upload_returns_placeholders_and_template_id() -> None:
    repository = FakeTemplateRepository()
    result = _validate(_request(), repository)

    assert result.ok is True
    assert result.errors == []
    assert result.placeholders == sorted(result.placeholders)
    assert result.template_id is not None
    assert repository.rows[0]["code"] == "acme_dd"
    assert repository.rows[0]["kind"] == "custom"


# --------------------------------------------------------------------------- router


def test_router_returns_422_with_itemised_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_contracts.generated.internal import TemplateDefinitionErrorOut, TemplateValidateResult

    def fake_validate(req: TemplateValidateRequest, **kwargs: object) -> TemplateValidateResult:
        del req, kwargs
        return TemplateValidateResult(
            template_id=uuid.uuid4(),
            code="acme_dd",
            version=1,
            ok=False,
            errors=[
                TemplateDefinitionErrorOut(
                    placeholder='item["x"].body',
                    message="docx 中的占位符未在映射 YAML 的 items 中定义",
                )
            ],
            placeholders=['item["x"].body'],
        )

    monkeypatch.setattr(templates_service, "validate_template", fake_validate)
    app = create_service_app("agent", routers=[(templates_router.router, "")])
    app.dependency_overrides[internal_principal] = _principal
    client = TestClient(app)

    response = client.post(
        "/internal/agent/templates",
        json=_request().model_dump(mode="json"),
    )

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "TEMPLATE_INVALID"
    assert body["errors"] == [
        {
            "placeholder": 'item["x"].body',
            "message": "docx 中的占位符未在映射 YAML 的 items 中定义",
        }
    ]
