"""`/internal/ingest/issuers/*` integration tests (T14 AC4 and the external_ref edge case)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from nexus_common.auth import (
    PRINCIPAL_HEADER,
    SERVICE_TOKEN_HEADER,
    Principal,
    encode_principal_header,
)
from nexus_common.config import get_settings
from nexus_ingest.adapters.sse import SSE_API
from nexus_ingest.app import create_app

SERVICE_TOKEN = "test-service-token-0123456789abcdef"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / "sse" / name).read_text(encoding="utf-8"))


def headers() -> dict[str, str]:
    principal = Principal(
        user_id=None,
        org_id=uuid.uuid4(),
        org_code="test-org",
        roles=frozenset(),
        group_codes=frozenset(),
        actor="svc:gateway",
    )
    return {
        SERVICE_TOKEN_HEADER: SERVICE_TOKEN,
        PRINCIPAL_HEADER: encode_principal_header(principal),
    }


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("NEXUS_ENV", "test")
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", SERVICE_TOKEN)
    get_settings.cache_clear()
    with TestClient(create_app()) as test_client:
        yield test_client
    get_settings.cache_clear()


@respx.mock
def test_search_issuers_returns_candidate_page(client: TestClient) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("search_page1.json")))

    response = client.get(
        "/internal/ingest/issuers/search",
        params={"exchange": "sse", "q": "高凯", "page": 1, "size": 10},
        headers=headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["page"], body["size"], body["total"]) == (1, 10, 2)
    assert body["items"][0]["external_ref"] == "SH-2024-0012"
    assert body["items"][0]["exchange"] == "sse"
    assert body["items"][0]["board"] == "star"


@respx.mock
def test_get_issuer_returns_candidate(client: TestClient) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("search_page1.json")))

    response = client.get("/internal/ingest/issuers/sse/SH-2024-0031", headers=headers())

    assert response.status_code == 200
    body = response.json()
    assert body["external_ref"] == "SH-2024-0031"
    assert body["name"] == "高凯新材料（上海）股份有限公司"
    assert body["audit_status"] == "上市委会议通过"


@respx.mock
def test_unknown_issuer_returns_404_issuer_not_found(client: TestClient) -> None:
    """AC4: the exchange has no such project -> 404 ISSUER_NOT_FOUND."""
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("search_page_empty.json")))

    response = client.get("/internal/ingest/issuers/sse/SH-9999-0000", headers=headers())

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == "ISSUER_NOT_FOUND"
    assert body["status"] == 404


@pytest.mark.parametrize("external_ref", ["BAD REF", "BAD!REF", "SH-2024-0012$", "x" * 65])
def test_external_ref_with_illegal_characters_is_422(client: TestClient, external_ref: str) -> None:
    response = client.get(f"/internal/ingest/issuers/sse/{external_ref}", headers=headers())

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("exchange", ["bse", "hkex"])
def test_unimplemented_exchange_returns_501(client: TestClient, exchange: str) -> None:
    response = client.get(
        "/internal/ingest/issuers/search",
        params={"exchange": exchange, "q": "高凯"},
        headers=headers(),
    )

    assert response.status_code == 501
    assert response.json()["code"] == "NOT_IMPLEMENTED"


def test_missing_service_token_is_401(client: TestClient) -> None:
    response = client.get("/internal/ingest/issuers/search", params={"exchange": "sse", "q": "高凯"})

    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"
