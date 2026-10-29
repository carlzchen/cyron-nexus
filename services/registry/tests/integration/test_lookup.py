"""Integration tests for /internal/registry/lookup (T17 AC1–AC3 + fixture environment edge case)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus_common.auth import Principal, internal_principal
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.errors import NexusError
from nexus_common.models import (
    Document,
    Entity,
    ExtractionRun,
    Fact,
    Project,
    ProjectDocument,
    ProjectGroup,
    RegistryFact,
)
from nexus_registry.app import app
from nexus_registry.providers import build_providers
from nexus_registry.providers.akshare import AkshareProvider
from nexus_registry.providers.gleif import GleifProvider, ProviderResult, RegistryFactDraft
from nexus_registry.providers.qcc import QccProvider
from nexus_registry.providers.tianyancha import TianyanchaProvider
from nexus_registry.service.lookup import lookup as lookup_service
from nexus_registry.service.types import EntityView, Skipped

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def no_external_provider_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests explicitly opt in with mocked provider lookup; never use user credentials/network.
    monkeypatch.setattr(TianyanchaProvider, "available", lambda self: False)
    monkeypatch.setattr(QccProvider, "available", lambda self: False)
    monkeypatch.setattr(AkshareProvider, "available", lambda self: False)
    monkeypatch.setattr(GleifProvider, "available", lambda self: False)


class EntityRepo(Repository[Entity]):
    model = Entity


class RegistryFactRepo(Repository[RegistryFact]):
    model = RegistryFact


class ProjectGroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class ProjectRepo(Repository[Project]):
    model = Project


class DocumentRepo(Repository[Document]):
    model = Document


class ExtractionRunRepo(Repository[ExtractionRun]):
    model = ExtractionRun


class ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument


class FactRepo(Repository[Fact]):
    model = Fact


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
    response = _raw_post(api, entity_id, kinds, **extra)
    assert response.status_code == 200, response.text
    return response.json()


def _raw_post(api: TestClient, entity_id: uuid.UUID, kinds: list[str], **extra: Any) -> Any:
    return api.post(
        "/internal/registry/lookup",
        json={"entity_id": str(entity_id), "fact_kinds": kinds, **extra},
    )


@contextmanager
def _api_as(org: uuid.UUID) -> Iterator[TestClient]:
    principal = Principal(
        user_id=None,
        org_id=org,
        org_code="registry-test",
        roles=frozenset(),
        group_codes=frozenset(),
        actor="svc:registry-test",
    )
    app.dependency_overrides[internal_principal] = lambda: principal
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _other_org(pg_urls: dict[str, str]) -> uuid.UUID:
    org = uuid.uuid4()
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO orgs(id, code, name, kind, created_by, updated_by) "
            "VALUES (%s, %s, 'Other registry org', 'broker', 't', 't')",
            (org, f"other-{org.hex[:10]}"),
        )
    return org


def _project(org: uuid.UUID, *, member: uuid.UUID | None = None, private_member: bool = False) -> uuid.UUID:
    """Create a project (optionally linking one entity through a fact) and return its id."""
    suffix = uuid.uuid4().hex[:8]
    with session_scope(org) as session:
        group = ProjectGroupRepo(session).add(org_id=org, code=f"g-{suffix}", name=f"组-{suffix}")
        group_id = group.id
    issuer_id = _public_entity(f"项目发行人-{suffix}", uscc=f"91310000{suffix.upper()[:6]}WXYU")
    with session_scope(org) as session:
        project = ProjectRepo(session).add(
            org_id=org,
            group_id=group_id,
            scenario="cn_ipo",
            exchange="sse",
            issuer_key=f"sse:{suffix}",
            title=f"项目-{suffix}",
            issuer_entity_id=issuer_id,
        )
        project_id = project.id
    sha256 = uuid.uuid4().hex + uuid.uuid4().hex
    if private_member:
        with session_scope(org) as session:
            document = DocumentRepo(session).add(
                org_id=org,
                source="upload",
                doc_type="contract",
                title=f"私有资料-{suffix}",
                object_key=f"private/{suffix}.pdf",
                sha256=sha256,
                mime_type="application/pdf",
                parse_status="parsed",
            )
            document_id = document.id
    else:
        with session_scope(None) as session:
            document = DocumentRepo(session).add(
                source="sse",
                doc_type="prospectus_filing",
                title=f"招股书-{suffix}",
                object_key=f"public/{suffix}.pdf",
                sha256=sha256,
                mime_type="application/pdf",
                parse_status="parsed",
            )
            document_id = document.id
    with session_scope(org) as session:
        run = ExtractionRunRepo(session).add(
            org_id=org,
            project_id=project_id,
            document_id=document_id,
            fact_kind="top_customer",
            model="fake",
            prompt_version="v1",
            status="succeeded",
        )
        run_id = run.id
        ProjectDocumentRepo(session).add(org_id=org, project_id=project_id, document_id=document_id)
    if member is not None:
        with session_scope(org if private_member else None) as session:
            FactRepo(session).add(
                org_id=org if private_member else None,
                document_id=document_id,
                extraction_run_id=run_id,
                kind="top_customer",
                payload={
                    "counterparty_name": "项目内客户",
                    "year": 2024,
                    "amount": {"value": "100", "currency": "CNY", "unit_text": "万元"},
                    "is_natural_person": False,
                    "rank": 1,
                },
                quote="项目内客户",
                page_start=1,
                page_end=1,
                verify_status="verified",
                merge_key=f"top_customer:{suffix}",
                subject_entity_id=member,
            )
    return project_id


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


def test_ac2_disabled_providers_are_reported(api: TestClient, org_id: uuid.UUID) -> None:
    entity_id = _public_entity(f"企查查未实现-{uuid.uuid4().hex[:8]}")

    result = _post(api, entity_id, ["basic"])

    skips = _skips(result)
    assert skips["qcc_mcp"] == "disabled"
    assert skips["akshare"] == "disabled"
    assert skips["gleif"] == "disabled"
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


def test_project_scope_allows_public_entity_and_project_owned_private_entity(
    pg_urls: dict[str, str], org_id: uuid.UUID, api: TestClient
) -> None:
    public_entity = _public_entity(f"公开候选-{uuid.uuid4().hex[:8]}")
    public_project = _project(org_id)

    public_result = _post(api, public_entity, ["basic"], project_id=str(public_project))
    assert public_result["entity_id"] == str(public_entity)

    private_entity = _private_entity(org_id, f"项目内私有实体-{uuid.uuid4().hex[:8]}")
    private_project = _project(org_id, member=private_entity, private_member=True)

    private_result = _post(api, private_entity, ["basic"], project_id=str(private_project))
    assert private_result["entity_id"] == str(private_entity)
    assert _skips(private_result)["qcc_mcp"] == "private_entity"


def test_project_scope_rejects_another_orgs_project(pg_urls: dict[str, str], org_id: uuid.UUID) -> None:
    project_id = _project(org_id)
    entity_id = _public_entity(f"跨机构-{uuid.uuid4().hex[:8]}")
    other_org = _other_org(pg_urls)

    with _api_as(other_org) as other_api:
        response = _raw_post(other_api, entity_id, ["basic"], project_id=str(project_id))

    assert response.status_code == 404
    assert response.json()["code"] == "PROJECT_NOT_FOUND"


def test_project_scope_rejects_private_entity_outside_project(
    pg_urls: dict[str, str], org_id: uuid.UUID
) -> None:
    project_id = _project(org_id)
    entity_id = _private_entity(org_id, f"项目外私有实体-{uuid.uuid4().hex[:8]}")

    with pytest.raises(NexusError) as excinfo:
        lookup_service(
            entity_id=entity_id,
            fact_kinds=["basic"],
            org_id=org_id,
            actor="svc:test",
            project_id=project_id,
        )

    assert excinfo.value.code == "ENTITY_NOT_FOUND"
    assert excinfo.value.status == 404


def test_default_chain_qcc_writes_and_reuses_cache(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity_id = _public_entity(f"QCC-chain-{uuid.uuid4().hex}")
    calls: list[uuid.UUID | None] = []
    monkeypatch.setattr(QccProvider, "available", lambda self: True)

    def fake_lookup(self: QccProvider, entity: EntityView, kinds: Any) -> ProviderResult:
        calls.append(self._org_id)
        now = datetime.now(UTC)
        return ProviderResult(
            [
                RegistryFactDraft(
                    fact_kind="basic",
                    payload={"name": "QCC company"},
                    queried_at=now,
                    valid_until=now + timedelta(days=30),
                    provider="qcc_mcp",
                )
            ]
        )

    monkeypatch.setattr(QccProvider, "lookup", fake_lookup)
    first = lookup_service(entity_id=entity_id, fact_kinds=["basic"], org_id=org_id, actor="svc:test")
    second = lookup_service(entity_id=entity_id, fact_kinds=["basic"], org_id=org_id, actor="svc:test")
    assert first.results[0].provider.root == "qcc_mcp"
    assert first.results[0].payload == {"name": "QCC company"}
    assert second.results[0].from_cache is True
    assert calls == [org_id]


def test_default_chain_akshare_keeps_all_holders_and_quota_skip(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity_id = _public_entity(f"AK-chain-{uuid.uuid4().hex}")
    calls: list[uuid.UUID | None] = []
    monkeypatch.setattr(QccProvider, "available", lambda self: True)
    monkeypatch.setattr(
        QccProvider,
        "lookup",
        lambda self, entity, kinds: ProviderResult(
            skipped=[Skipped(provider="qcc_mcp", reason="quota_exhausted")]
        ),
    )
    monkeypatch.setattr(AkshareProvider, "available", lambda self: True)

    def fake_lookup(self: AkshareProvider, entity: EntityView, kinds: Any) -> ProviderResult:
        calls.append(self._org_id)
        now = datetime.now(UTC)
        return ProviderResult(
            [
                RegistryFactDraft(
                    fact_kind="shareholder",
                    payload={"holders": [{"holder_name": name, "holder_type": "company"}]},
                    queried_at=now,
                    valid_until=now + timedelta(days=30),
                    provider="akshare",
                )
                for name in ("甲股东", "乙股东")
            ]
        )

    monkeypatch.setattr(AkshareProvider, "lookup", fake_lookup)
    first = lookup_service(entity_id=entity_id, fact_kinds=["shareholder"], org_id=org_id, actor="svc:test")
    second = lookup_service(entity_id=entity_id, fact_kinds=["shareholder"], org_id=org_id, actor="svc:test")
    assert first.results[0].provider.root == "akshare"
    assert [h["holder_name"] for h in first.results[0].payload["holders"]] == ["甲股东", "乙股东"]
    assert second.results[0].payload == first.results[0].payload
    assert second.results[0].from_cache is True
    assert {item.provider.root: item.reason for item in first.skipped}["qcc_mcp"] == "quota_exhausted"
    assert calls == [org_id]


def test_default_chain_does_not_call_external_providers_for_private_entity(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity_id = _private_entity(org_id, f"private-{uuid.uuid4().hex}")

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("private entity must not leave the platform")

    monkeypatch.setattr(QccProvider, "available", lambda self: True)
    monkeypatch.setattr(AkshareProvider, "available", lambda self: True)
    monkeypatch.setattr(QccProvider, "lookup", unexpected)
    monkeypatch.setattr(AkshareProvider, "lookup", unexpected)
    result = lookup_service(entity_id=entity_id, fact_kinds=["basic"], org_id=org_id, actor="svc:test")
    skips = {item.provider.root: item.reason for item in result.skipped}
    assert skips["qcc_mcp"] == skips["akshare"] == "private_entity"


def test_default_gleif_chain_preserves_parent_batch_and_replaces_cache(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity_id = _public_entity(f"GLEIF-chain-{uuid.uuid4().hex}", lei="5493001KJTIIGC8Y1R12")
    calls: list[int] = []
    monkeypatch.setattr(GleifProvider, "available", lambda self: True)

    def fake_lookup(self: GleifProvider, entity: EntityView, kinds: Any) -> ProviderResult:
        calls.append(1)
        assert entity.lei == "5493001KJTIIGC8Y1R12"
        now = datetime.now(UTC)
        parents = (
            [("direct", "直接母公司"), ("ultimate", "最终母公司")]
            if len(calls) == 1
            else [("direct", "新母公司")]
        )
        return ProviderResult(
            [
                RegistryFactDraft(
                    fact_kind="parent",
                    payload={"parent_name": name, "relation": relation},
                    queried_at=now,
                    valid_until=now + timedelta(days=30),
                    provider="gleif",
                )
                for relation, name in parents
            ]
        )

    monkeypatch.setattr(GleifProvider, "lookup", fake_lookup)
    first = lookup_service(entity_id=entity_id, fact_kinds=["parent"], org_id=org_id, actor="svc:test")
    cached = lookup_service(entity_id=entity_id, fact_kinds=["parent"], org_id=org_id, actor="svc:test")
    assert {r.payload["relation"] for r in first.results} == {"direct", "ultimate"}
    assert {r.payload["relation"] for r in cached.results} == {"direct", "ultimate"}
    assert all(r.from_cache for r in cached.results)
    assert len(calls) == 1
    refreshed = lookup_service(
        entity_id=entity_id, fact_kinds=["parent"], org_id=org_id, actor="svc:test", force_refresh=True
    )
    assert [r.payload["parent_name"] for r in refreshed.results] == ["新母公司"]
    cached_again = lookup_service(entity_id=entity_id, fact_kinds=["parent"], org_id=org_id, actor="svc:test")
    assert [r.payload["parent_name"] for r in cached_again.results] == ["新母公司"]
    assert len(calls) == 2
    # Graph consumers must not revive historical parents after a refresh.
    from nexus_graph.repo.graph import registry_facts_for_entities

    with session_scope(None) as session:
        graph_facts = registry_facts_for_entities(session, [entity_id])
        assert [fact.payload["parent_name"] for fact in graph_facts] == ["新母公司"]


def test_default_gleif_partial_parent_error_is_not_cached(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity_id = _public_entity(f"GLEIF-error-{uuid.uuid4().hex}")
    calls: list[int] = []
    monkeypatch.setattr(GleifProvider, "available", lambda self: True)

    def fake_lookup(self: GleifProvider, entity: EntityView, kinds: Any) -> ProviderResult:
        calls.append(1)
        now = datetime.now(UTC)
        draft = RegistryFactDraft(
            fact_kind="parent",
            payload={"parent_name": "直接母公司", "relation": "direct"},
            queried_at=now,
            valid_until=now + timedelta(days=30),
            provider="gleif",
        )
        return ProviderResult([draft], skipped=[Skipped(provider="gleif", reason="error")])

    monkeypatch.setattr(GleifProvider, "lookup", fake_lookup)
    for _ in range(2):
        result = lookup_service(entity_id=entity_id, fact_kinds=["parent"], org_id=org_id, actor="svc:test")
        assert not result.results
        assert {item.provider.root: item.reason for item in result.skipped}["gleif"] == "error"
    assert len(calls) == 2


def _kyb_project(org: uuid.UUID, uscc: str, private_name: str) -> tuple[uuid.UUID, uuid.UUID]:
    suffix = uuid.uuid4().hex[:8]
    private_id = _private_entity(org, private_name, uscc=uscc)
    with session_scope(org) as session:
        group = ProjectGroupRepo(session).add(org_id=org, code=f"k-{suffix}", name="KYB 组")
        project = ProjectRepo(session).add(
            org_id=org,
            group_id=group.id,
            scenario="kyb",
            exchange=None,
            issuer_key=f"kyb:{uscc}",
            title="测试项目",
            issuer_entity_id=private_id,
            completeness="incomplete",
        )
        return project.id, private_id


def test_kyb_discovery_verifies_public_root_and_follows_company_holders(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    from types import SimpleNamespace

    from nexus_registry.service.enrich import enrich_project

    # Public entities carry a globally unique USCC (entities_uscc_uq on org_id IS NULL), and this
    # module shares one Postgres session with the other registry tests. A random root code keeps this
    # synthetic KYB fixture from colliding with the recorded 颖泰 entity replayed in
    # test_lookup_tianyancha.py. Keep the shape the CHECK constraint requires: 2 chars, 6 digits, 10 chars.
    root_code = f"91{uuid.uuid4().int % 1_000_000:06d}{uuid.uuid4().hex[:10].upper()}"
    child_code = "91310000MA1FL0TX7X"
    project_id, private_id = _kyb_project(org_id, root_code, "不能外发的机构私有名称")
    searches: list[str] = []

    class Hits(list):
        skipped: ClassVar[list[Any]] = []

    def search(self: Any, query: str, **kwargs: Any) -> Hits:
        searches.append(query)
        return Hits([SimpleNamespace(uscc=root_code, name="公开工商企业")])

    monkeypatch.setattr(TianyanchaProvider, "search", search)

    class FakePublicProvider:
        name = "qcc_mcp"

        def skip_reason(self: Any, *, private_entity: bool, env: str) -> None:
            assert not private_entity
            return None

        def fetch(
            self: Any, *, entity: EntityView, fact_kind: str, session: Session
        ) -> dict[str, Any] | None:
            assert entity.org_id is None
            if fact_kind == "basic":
                return {"name": entity.name}
            if fact_kind != "shareholder":
                return None
            if entity.uscc == root_code:
                return {
                    "holders": [
                        {
                            "holder_name": "公开子公司",
                            "holder_type": "company",
                            "holder_uscc": child_code,
                            "ratio": {"value": "0.60"},
                        },
                        {
                            "holder_name": "个人股东",
                            "holder_type": "natural_person",
                            "ratio": {"value": "0.40"},
                        },
                    ]
                }
            return {
                "holders": [
                    {"holder_name": "第二层个人", "holder_type": "natural_person", "ratio": {"value": "1.0"}}
                ]
            }

    lookup_module = importlib.import_module("nexus_registry.service.lookup")
    monkeypatch.setattr(lookup_module, "_default_chain", lambda *args: [FakePublicProvider()])
    result = enrich_project(org_id=org_id, actor="svc:test", project_id=project_id, run_no=1, trace_id="test")
    assert result["looked_up"] == 2
    assert result["kyb_incomplete"] is False
    assert searches == [root_code]
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        assert project is not None
        root = session.get(Entity, project.issuer_entity_id)
        assert root is not None
        assert root.org_id is None
        assert root.name == "公开工商企业"
        assert project.issuer_entity_id != private_id
        assert session.get(Entity, private_id).name == "不能外发的机构私有名称"
        rows = list(
            session.scalars(
                select(RegistryFact).where(
                    RegistryFact.fact_kind == "shareholder", RegistryFact.entity_id.in_([root.id])
                )
            ).all()
        )
        assert len(rows) == 1
    with session_scope(None) as session:
        child = session.scalars(
            select(Entity).where(Entity.uscc == child_code, Entity.org_id.is_(None))
        ).one()
        assert session.scalars(
            select(RegistryFact).where(
                RegistryFact.entity_id == child.id, RegistryFact.fact_kind == "shareholder"
            )
        ).one()


def test_kyb_discovery_never_reparents_existing_private_evidence(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from nexus_registry.service.enrich import enrich_project

    code = "91110108777062155Q"
    project_id, private_id = _kyb_project(org_id, code, "私有主体")
    with session_scope(org_id) as session:
        RegistryFactRepo(session).add(
            org_id=org_id,
            entity_id=private_id,
            provider="document",
            fact_kind="basic",
            payload={"name": "私有主体"},
            raw_digest="a" * 64,
            queried_at=datetime.now(UTC),
            valid_until=datetime.now(UTC) + timedelta(days=30),
        )

    class Hits(list):
        skipped: ClassVar[list[Any]] = []

    monkeypatch.setattr(
        TianyanchaProvider,
        "search",
        lambda self, query, **kwargs: Hits([SimpleNamespace(uscc=code, name="公开企业")]),
    )
    result = enrich_project(org_id=org_id, actor="svc:test", project_id=project_id, run_no=1, trace_id="test")
    assert result["kyb_incomplete"] is True
    assert result["looked_up"] == 0
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        assert project is not None
        assert project.issuer_entity_id == private_id
        assert session.get(Entity, private_id).name == "私有主体"


def test_kyb_discovery_refuses_nonmatching_public_search_results(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from nexus_registry.service.enrich import enrich_project

    code = "91110108777062155R"
    project_id, private_id = _kyb_project(org_id, code, "私有名称")

    class Hits(list):
        skipped: ClassVar[list[Any]] = []

    monkeypatch.setattr(
        TianyanchaProvider,
        "search",
        lambda self, query, **kwargs: Hits([SimpleNamespace(uscc="91310000MA1FL0TX7X", name="其他公司")]),
    )
    monkeypatch.setattr(QccProvider, "search", lambda self, query, **kwargs: Hits())
    result = enrich_project(org_id=org_id, actor="svc:test", project_id=project_id, run_no=1, trace_id="test")
    assert result["kyb_incomplete"] is True
    assert result["looked_up"] == 0
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        assert project is not None
        assert project.issuer_entity_id == private_id


def test_kyb_discovery_limits_external_company_queries(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    from types import SimpleNamespace

    from nexus_registry.service.enrich import enrich_project

    code = "91110108777062155T"
    project_id, _ = _kyb_project(org_id, code, "私有名称")

    class Hits(list):
        skipped: ClassVar[list[Any]] = []

    monkeypatch.setattr(
        TianyanchaProvider,
        "search",
        lambda self, query, **kwargs: Hits([SimpleNamespace(uscc=code, name="公开企业")]),
    )
    calls: list[str] = []

    class FakePublicProvider:
        name = "qcc_mcp"

        def skip_reason(self: Any, *, private_entity: bool, env: str) -> None:
            return None

        def fetch(
            self: Any, *, entity: EntityView, fact_kind: str, session: Session
        ) -> dict[str, Any] | None:
            if fact_kind != "shareholder":
                return None
            calls.append(entity.uscc or "")
            if entity.uscc == code:
                return {
                    "holders": [
                        {
                            "holder_name": f"公司{i}",
                            "holder_type": "company",
                            "holder_uscc": f"91110108{i:010d}",
                            "ratio": {"value": "0.01"},
                        }
                        for i in range(60)
                    ]
                }
            return {
                "holders": [
                    {"holder_name": "自然人", "holder_type": "natural_person", "ratio": {"value": "1"}}
                ]
            }

    monkeypatch.setattr(
        importlib.import_module("nexus_registry.service.lookup"),
        "_default_chain",
        lambda *args: [FakePublicProvider()],
    )
    result = enrich_project(org_id=org_id, actor="svc:test", project_id=project_id, run_no=1, trace_id="test")
    assert result["looked_up"] == 50
    assert len(calls) == 50
    assert result["kyb_incomplete"] is True


def test_kyb_discovery_existing_public_entity_still_requires_source_verification(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_registry.service.enrich import enrich_project
    from nexus_registry.service.kyb_discovery import _public_entity

    code = "91110108777062155W"
    project_id, private_id = _kyb_project(org_id, code, "私有名称")
    _public_entity(code, "未核验名称", "svc:test")

    class Hits(list):
        skipped: ClassVar[list[Any]] = []

    searches: list[str] = []

    def search(self: Any, query: str, **kwargs: Any) -> Hits:
        searches.append(query)
        return Hits()

    monkeypatch.setattr(TianyanchaProvider, "search", search)
    monkeypatch.setattr(QccProvider, "search", search)
    result = enrich_project(org_id=org_id, actor="svc:test", project_id=project_id, run_no=1, trace_id="test")
    assert result["kyb_incomplete"] is True
    assert searches == [code, code]
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        assert project is not None
        assert project.issuer_entity_id == private_id


def test_kyb_provider_budget_survives_retries_and_fails_closed(
    org_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from nexus_common.errors import TransientError
    from nexus_common.models import ProjectRun
    from nexus_registry.service import kyb_budget as budget_module

    code = "91110108777062155X"
    project_id, _ = _kyb_project(org_id, code, "私有名称")
    with session_scope(org_id) as session:
        session.add(
            ProjectRun(
                org_id=org_id,
                project_id=project_id,
                run_no=1,
                status="running",
                created_by="svc:test",
                updated_by="svc:test",
            )
        )
    monkeypatch.setattr(budget_module, "MAX_KYB_PROVIDER_CALLS", 3)

    def attempt() -> bool:
        with budget_module.kyb_budget(org_id, project_id, 1):
            try:
                budget_module.reserve_kyb_tool_call()
                return True
            except TransientError:
                return False

    with ThreadPoolExecutor(max_workers=5) as pool:
        attempts = list(pool.map(lambda _: attempt(), range(5)))
    assert sum(attempts) == 3
    with budget_module.kyb_budget(org_id, project_id, 1) as budget:
        with pytest.raises(TransientError):
            budget_module.reserve_kyb_tool_call()
        assert budget.exhausted
    with session_scope(org_id) as session:
        run = session.scalar(select(ProjectRun).where(ProjectRun.project_id == project_id))
        assert run is not None
        assert run.kyb_provider_calls == 3
        run.status = "cancelled"
    with budget_module.kyb_budget(org_id, project_id, 1):
        with pytest.raises(TransientError):
            budget_module.reserve_kyb_tool_call()
    with budget_module.kyb_budget(org_id, project_id, 2):
        with pytest.raises(TransientError):
            budget_module.reserve_kyb_tool_call()
