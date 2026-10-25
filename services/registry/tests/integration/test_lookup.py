"""Integration tests for /internal/registry/lookup (T17 AC1–AC3 + fixture environment edge case)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from nexus_common.auth import Principal, internal_principal
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import Entity, RegistryFact
from nexus_registry.app import app
from nexus_registry.providers import build_providers
from nexus_registry.service.lookup import lookup as lookup_service
from nexus_registry.service.types import EntityView

pytestmark = pytest.mark.integration


class EntityRepo(Repository[Entity]):
    model = Entity


class RegistryFactRepo(Repository[RegistryFact]):
    model = RegistryFact


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str]) -> None:
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def api(org_id: uuid.UUID) -> Any:
    """TestClient with the internal-service auth dependency replaced by a fixed principal."""
    principal = Principal(
        user_id=None,
        org_id=org_id,
        org_code="registry-test",
        roles=frozenset(),
        group_codes=frozenset(),
        actor="svc:registry-test",
    )
    app.dependency_overrides[internal_principal] = lambda: principal
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _public_entity(name: str, **values: Any) -> uuid.UUID:
    with session_scope(None) as session:
        entity = EntityRepo(session).add(kind="company", name=name, **values)
        return entity.id


def _private_entity(org: uuid.UUID, name: str, **values: Any) -> uuid.UUID:
    with session_scope(org) as session:
        entity = EntityRepo(session).add(org_id=org, kind="company", name=name, **values)
        return entity.id


def _skips(result: dict[str, Any]) -> dict[str, str]:
    return {item["provider"]: item["reason"] for item in result["skipped"]}


def _post(api: TestClient, entity_id: uuid.UUID, kinds: list[str], **extra: Any) -> dict[str, Any]:
    response = api.post(
        "/internal/registry/lookup",
        json={"entity_id": str(entity_id), "fact_kinds": kinds, **extra},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_ac1_valid_cache_short_circuits_all_providers(pg_urls: dict[str, str], org_id: uuid.UUID) -> None:
    entity_id = _public_entity(f"缓存命中-{uuid.uuid4().hex[:8]}")
    now = datetime.now(UTC)
    with session_scope(None) as session:
        RegistryFactRepo(session).add(
            org_id=None,
            entity_id=entity_id,
            provider="document",
            fact_kind="basic",
            payload={"name": "来自缓存的名称"},
            raw_digest="0" * 64,
            queried_at=now - timedelta(days=1),
            valid_until=now + timedelta(days=29),
        )

    class SpyProvider:
        name = "document"
        calls = 0

        def skip_reason(self, *, private_entity: bool, env: str) -> None:
            return None

        def fetch(self, *, entity: EntityView, fact_kind: str, session: Session) -> dict[str, Any]:
            self.calls += 1
            return {"name": "不应被调用"}

    spy = SpyProvider()
    result = lookup_service(
        entity_id=entity_id,
        fact_kinds=["basic"],
        org_id=org_id,
        actor="svc:test",
        providers=[spy],  # type: ignore[list-item]
    )

    assert result.results[0].from_cache is True
    assert result.results[0].provider.root == "document"
    assert result.results[0].payload == {"name": "来自缓存的名称"}
    assert spy.calls == 0
    assert result.skipped == []


def test_ac2_qcc_mcp_is_skipped_as_not_implemented(api: TestClient, org_id: uuid.UUID) -> None:
    entity_id = _public_entity(f"企查查未实现-{uuid.uuid4().hex[:8]}")

    result = _post(api, entity_id, ["basic"])

    skips = _skips(result)
    assert skips["qcc_mcp"] == "not_implemented"
    assert skips["akshare"] == "not_implemented"
    assert skips["gleif"] == "not_implemented"
    assert result["results"] == []


def test_ac3_private_entity_skips_external_providers(api: TestClient, org_id: uuid.UUID) -> None:
    entity_id = _private_entity(org_id, f"私有实体-{uuid.uuid4().hex[:8]}")

    result = _post(api, entity_id, ["basic"])

    skips = _skips(result)
    assert skips["qcc_mcp"] == "private_entity"
    assert skips["akshare"] == "private_entity"
    assert skips["gleif"] == "private_entity"


def test_edge_fixture_layer_is_disabled_in_prod(pg_urls: dict[str, str], org_id: uuid.UUID) -> None:
    entity_id = _public_entity(f"生产环境-fx-{uuid.uuid4().hex[:8]}")

    result = lookup_service(
        entity_id=entity_id,
        fact_kinds=["shareholder"],
        org_id=org_id,
        actor="svc:test",
        env="prod",
    )

    assert "fixture" in {item.provider.root for item in result.skipped}
    assert {item.provider.root: item.reason for item in result.skipped}["fixture"] == "disabled"
    assert result.results == []


def test_fixture_layer_returns_payload_in_test_env(
    pg_urls: dict[str, str], org_id: uuid.UUID, tmp_path: Any
) -> None:
    entity_id = _public_entity(f"离线样例-{uuid.uuid4().hex[:8]}")
    (tmp_path / "sample.json").write_text(
        json.dumps(
            {
                "entities": [
                    {
                        "entity_id": str(entity_id),
                        "facts": {
                            "basic": {
                                "name": "离线样例有限公司",
                                "uscc": "91310000MA1FL0TX7X",
                            }
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    providers = build_providers(env="test", fixture_dir=tmp_path)
    first = lookup_service(
        entity_id=entity_id,
        fact_kinds=["basic"],
        org_id=org_id,
        actor="svc:test",
        providers=providers,
    )
    assert first.results[0].provider.root == "fixture"
    assert first.results[0].from_cache is False

    second = lookup_service(
        entity_id=entity_id,
        fact_kinds=["basic"],
        org_id=org_id,
        actor="svc:test",
        providers=providers,
    )
    assert second.results[0].provider.root == "fixture"
    assert second.results[0].from_cache is True


def test_document_layer_generates_basic_from_entity_attributes(
    pg_urls: dict[str, str], org_id: uuid.UUID
) -> None:
    entity_id = _public_entity(
        f"文档层-{uuid.uuid4().hex[:8]}",
        uscc="91310000MA1FL0TX7X",
        attrs={"registered_address": "上海市示例路 1 号", "status": "存续"},
    )

    result = lookup_service(
        entity_id=entity_id,
        fact_kinds=["basic"],
        org_id=org_id,
        actor="svc:test",
    )

    assert len(result.results) == 1
    fact = result.results[0]
    assert fact.provider.root == "document"
    assert fact.from_cache is False
    assert fact.payload["registered_address"] == "上海市示例路 1 号"
    assert fact.payload["status"] == "active"

    with session_scope(None) as session:
        stored = RegistryFactRepo(session).list(RegistryFact.entity_id == entity_id)
        assert len(stored) == 1
        assert stored[0].valid_until > stored[0].queried_at
