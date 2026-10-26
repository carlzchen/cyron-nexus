"""`/internal/ingest/issuers/*` integration tests (T14 AC4, T29 AC1 and the external_ref edge case)."""

from __future__ import annotations

import copy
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
from nexus_ingest.adapters.bse import BSE_SEARCH_URL
from nexus_ingest.adapters.hkex import HKEX_APPACTIVE_URL
from nexus_ingest.adapters.sse import SSE_API
from nexus_ingest.app import create_app

SERVICE_TOKEN = "test-service-token-0123456789abcdef"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def load_json(name: str) -> Any:
    """Real SSE recording; see tests/fixtures/README.md."""
    return json.loads((FIXTURES / "sse" / name).read_text(encoding="utf-8"))


def load_exchange_json(exchange: str, name: str) -> Any:
    """Real recording for another exchange (bse/hkex); see tests/fixtures/README.md."""
    return json.loads((FIXTURES / exchange / name).read_text(encoding="utf-8"))


def bse_jsonp(payload: Any) -> str:
    """Wrap a recorded BSE payload the way www.bse.cn returns it (``null(...)``)."""
    return "null(" + json.dumps(payload, ensure_ascii=False) + ")"


def empty_search_payload() -> dict[str, Any]:
    payload = copy.deepcopy(load_json("real_search_moore.json"))
    payload["pageHelp"]["data"] = []
    return payload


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
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("real_search_moore.json")))

    response = client.get(
        "/internal/ingest/issuers/search",
        params={"exchange": "sse", "q": "摩尔线程", "page": 1, "size": 10},
        headers=headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["page"], body["size"], body["total"]) == (1, 10, 1)
    assert body["items"][0]["external_ref"] == "2098"
    assert body["items"][0]["exchange"] == "sse"
    assert body["items"][0]["board"] == "star"
    assert body["items"][0]["name"].startswith("摩尔线程")


@respx.mock
def test_get_issuer_returns_candidate(client: TestClient) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("real_by_ref_2098.json")))

    response = client.get("/internal/ingest/issuers/sse/2098", headers=headers())

    assert response.status_code == 200
    body = response.json()
    assert body["external_ref"] == "2098"
    assert body["name"] == "摩尔线程智能科技（北京）股份有限公司"
    assert body["audit_status"] == "注册生效"


@respx.mock
def test_unknown_issuer_returns_404_issuer_not_found(client: TestClient) -> None:
    """AC4: the exchange has no such project -> 404 ISSUER_NOT_FOUND."""
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=empty_search_payload()))

    response = client.get("/internal/ingest/issuers/sse/9999", headers=headers())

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


@respx.mock
def test_bse_search_returns_candidate_page(client: TestClient) -> None:
    """bse is supported by the internal contract; the recorded response is forwarded as a 200 page."""
    respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, text=bse_jsonp(load_exchange_json("bse", "real_search_wanda.json")))
    )

    response = client.get(
        "/internal/ingest/issuers/search",
        params={"exchange": "bse", "q": "万达", "page": 1, "size": 5},
        headers=headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["page"], body["size"], body["total"]) == (1, 5, 1)
    candidate = body["items"][0]
    assert candidate["exchange"] == "bse"
    assert candidate["external_ref"] == "GF2023110003"
    assert candidate["name"] == "江苏万达特种轴承股份有限公司"
    assert candidate["board"] == "bse"


@respx.mock
def test_hkex_search_returns_candidate_page(client: TestClient) -> None:
    """hkex is supported by the internal contract; search filters the recorded applicant list."""
    respx.get(HKEX_APPACTIVE_URL).mock(
        return_value=httpx.Response(200, json=load_exchange_json("hkex", "real_appactive_sehk_c.json"))
    )

    response = client.get(
        "/internal/ingest/issuers/search",
        params={"exchange": "hkex", "q": "集團", "page": 1, "size": 5},
        headers=headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["page"], body["size"]) == (1, 5)
    assert body["total"] >= 1
    assert body["items"]
    assert all(item["exchange"] == "hkex" for item in body["items"])
    assert all("集團" in item["name"] for item in body["items"])


def test_missing_service_token_is_401(client: TestClient) -> None:
    response = client.get("/internal/ingest/issuers/search", params={"exchange": "sse", "q": "高凯"})

    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"
