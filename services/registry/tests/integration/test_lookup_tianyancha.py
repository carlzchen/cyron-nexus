"""Integration tests for the Tianyancha layer inside /internal/registry/lookup (T100).

The provider is replayed against the recorded real Markdown responses with respx; Postgres
comes from the shared testcontainers fixture, so only the lookup/persistence path is real.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import Entity, RegistryFact
from nexus_registry import service as _registry_service  # noqa: F401  # breaks providers <-> lookup cycle
from nexus_registry.providers.quota import QuotaLedger
from nexus_registry.providers.tianyancha import TianyanchaProvider, clear_entitlement_cache
from nexus_registry.service.lookup import lookup as lookup_service

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/tianyancha"
URL = "https://tianyancha.test/mcp"
ENTITY_NAME = "北京颖泰嘉和生物科技股份有限公司"
USCC = "91110108777062155P"


class EntityRepo(Repository[Entity]):
    model = Entity


class RegistryFactRepo(Repository[RegistryFact]):
    model = RegistryFact


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str]) -> Iterator[None]:
    reset_engine()
    yield
    reset_engine()


def _response(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["response"]


def _replayed_route() -> respx.Route:
    return respx.post(URL).mock(
        side_effect=[
            httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": "init", "result": {}},
                headers={"Mcp-Session-Id": "sess-int"},
            ),
            httpx.Response(202),
            httpx.Response(200, json=_response("real_search_companies.json")),
            httpx.Response(200, json=_response("real_registration_info.json")),
        ]
    )


def _provider() -> TianyanchaProvider:
    return TianyanchaProvider(
        api_key="test-key",
        url=URL,
        ledger=QuotaLedger(persist=lambda _: None, quotas={"tianyancha_mcp": 200}),
        call_sink=lambda _: None,
        rate_limiter=lambda *_: True,
        breaker=lambda _name, fn: fn(),
    )


def _entity(org: uuid.UUID | None, name: str) -> uuid.UUID:
    """Return the entity for this USCC, reusing a public row another test already created.

    ``entities_uscc_uq`` makes a USCC unique per org (and global for org_id IS NULL), and the whole
    registry suite shares one Postgres session. Several tests legitimately reference the same real
    company (北京颖泰嘉和, 91110108777062155P), so creating a second public row would violate the
    constraint. The recorded replay and the assertions below still exercise the real lookup path.
    """
    with session_scope(org) as session:
        if org is None:
            existing = session.scalar(
                select(Entity).where(Entity.uscc == USCC, Entity.org_id.is_(None), Entity.is_deleted == 0)
            )
            if existing is not None:
                return existing.id
        created = EntityRepo(session).add(org_id=org, kind="company", name=name, uscc=USCC)
        return created.id


def _stored_facts(entity_id: uuid.UUID) -> list[RegistryFact]:
    with session_scope(None) as session:
        return RegistryFactRepo(session).list(RegistryFact.entity_id == entity_id)


@respx.mock
def test_lookup_persists_tianyancha_basic_fact(pg_urls: dict[str, str], org_id: uuid.UUID) -> None:
    """AC1: the chain writes a tianyancha_mcp basic fact with the recorded registration data."""
    clear_entitlement_cache()
    route = _replayed_route()
    entity_id = _entity(None, ENTITY_NAME)

    result = lookup_service(
        entity_id=entity_id,
        fact_kinds=["basic"],
        org_id=org_id,
        actor="svc:test",
        providers=[_provider()],
    )

    assert len(result.results) == 1
    fact = result.results[0]
    assert fact.provider.root == "tianyancha_mcp"
    assert fact.fact_kind.root == "basic"
    assert fact.from_cache is False
    assert fact.payload["uscc"] == USCC
    assert fact.payload["legal_rep"] == "陈伯阳"
    assert fact.payload["status"] == "active"

    stored = _stored_facts(entity_id)
    assert [(row.provider, row.fact_kind) for row in stored] == [("tianyancha_mcp", "basic")]
    assert stored[0].payload["uscc"] == USCC
    assert len(route.calls) == 4


@respx.mock
def test_private_entity_is_never_sent_to_tianyancha(pg_urls: dict[str, str], org_id: uuid.UUID) -> None:
    """Edge case: a private entity is skipped without a single outbound request."""
    clear_entitlement_cache()
    route = respx.post(URL).mock(return_value=httpx.Response(500))
    entity_id = _entity(org_id, f"私有企业-{uuid.uuid4().hex[:8]}")

    result = lookup_service(
        entity_id=entity_id,
        fact_kinds=["basic"],
        org_id=org_id,
        actor="svc:test",
        providers=[_provider()],
    )

    assert result.results == []
    assert [(skip.provider.root, skip.reason) for skip in result.skipped] == [
        ("tianyancha_mcp", "private_entity")
    ]
    assert len(route.calls) == 0
    assert _stored_facts(entity_id) == []
