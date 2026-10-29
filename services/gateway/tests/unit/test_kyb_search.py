"""POST /kyb/search: name-first KYB entry (contracts/openapi.yaml#/paths/~1kyb~1search)."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from nexus_common.auth import Principal
from nexus_gateway.app import create_app
from nexus_gateway.deps import gateway_principal
from nexus_gateway.routers import kyb


def _client(monkeypatch: pytest.MonkeyPatch, result: dict) -> tuple[TestClient, list[dict]]:
    org, user = uuid4(), uuid4()
    principal = Principal(
        user_id=user,
        org_id=org,
        org_code="test",
        roles=frozenset({"analyst"}),
        group_codes=frozenset(),
        actor=f"user:{user}",
    )
    calls: list[dict] = []

    def fake_call_internal(principal, service, method, path, *, payload=None, params=None):
        calls.append({"service": service, "method": method, "path": path, "payload": payload})
        return result

    app = create_app()
    app.dependency_overrides[gateway_principal] = lambda: principal
    monkeypatch.setattr(kyb, "call_internal", fake_call_internal)
    return TestClient(app), calls


def test_search_returns_candidates_with_identifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The user needs USCC/LEI/CR to double-check on the official registry, so they are passed through."""
    client, calls = _client(
        monkeypatch,
        {
            "hits": [
                {
                    "entity_id": None,
                    "name": "示例科技有限公司",
                    "uscc": "91110108777062155P",
                    "lei": None,
                    "hk_cr_no": None,
                    "provider": "tianyancha_mcp",
                    "confidence": "0.93",
                    "registered_address": "北京市",
                    "status_text": "存续",
                },
                {
                    "entity_id": None,
                    "name": "Example (HK) Limited",
                    "uscc": None,
                    "lei": "549300ZHRXVJK0XLDL63",
                    "hk_cr_no": "1234567",
                    "provider": "gleif",
                    "confidence": "0.81",
                    "registered_address": "Hong Kong",
                    "status_text": "ACTIVE",
                },
            ],
            "skipped": [{"provider": "qcc_mcp", "reason": "disabled", "detail": None}],
        },
    )

    response = client.post("/api/v1/kyb/search", json={"query": "示例科技"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert [hit["name"] for hit in body["hits"]] == ["示例科技有限公司", "Example (HK) Limited"]
    assert body["hits"][0]["uscc"] == "91110108777062155P"
    assert body["hits"][1]["hk_cr_no"] == "1234567"
    assert body["skipped"] == [{"provider": "qcc_mcp", "reason": "disabled", "detail": None}]
    assert calls == [
        {
            "service": "registry",
            "method": "POST",
            "path": "/internal/registry/search",
            "payload": {"query": "示例科技", "query_type": "name", "limit": 10, "include_local": False},
        }
    ]


def test_search_rejects_an_empty_query(monkeypatch: pytest.MonkeyPatch) -> None:
    client, calls = _client(monkeypatch, {"hits": [], "skipped": []})

    response = client.post("/api/v1/kyb/search", json={"query": ""})

    assert response.status_code == 422
    assert calls == []
