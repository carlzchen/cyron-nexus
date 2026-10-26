"""GET /issuers/search exchange coverage (T95 AC1/AC2 and the degraded-upstream edge case).

The gateway is exercised through FastAPI with a mocked ingest (respx); no containers are needed.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from nexus_common.auth import Principal
from nexus_common.config import get_settings
from nexus_gateway.app import create_app
from nexus_gateway.deps import gateway_principal

INGEST_URL = "http://localhost:8001"
SEARCH_URL = f"{INGEST_URL}/internal/ingest/issuers/search"
PRINCIPAL = Principal(
    user_id=uuid.uuid4(),
    org_id=uuid.uuid4(),
    org_code="broker-a",
    roles=frozenset({"analyst"}),
    group_codes=frozenset({"g1"}),
    actor="user:test",
)

_BOARD = {"sse": "star", "szse": "chinext", "bse": "bse", "hkex": "hk_main"}


def candidate(exchange: str) -> dict[str, Any]:
    return {
        "exchange": exchange,
        "external_ref": f"{exchange.upper()}001",
        "name": f"{exchange.upper()} Issuer",
        "board": _BOARD[exchange],
        "audit_status": "已受理",
        "sponsor": None,
        "accepted_on": "2026-01-02",
        "updated_on": "2026-02-03",
    }


def page(exchange: str, *, total: int = 1) -> dict[str, Any]:
    return {"items": [candidate(exchange)], "page": 1, "size": 20, "total": total}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("NEXUS_ENV", "test")
    get_settings.cache_clear()
    app = create_app()
    app.dependency_overrides[gateway_principal] = lambda: PRINCIPAL
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


@pytest.mark.parametrize("exchange", ["bse", "hkex"])
@respx.mock
def test_exchange_is_forwarded_to_ingest(client: TestClient, exchange: str) -> None:
    """AC1: bse/hkex are forwarded and the ingest candidate page is returned unchanged."""
    route = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json=page(exchange)))

    response = client.get("/api/v1/issuers/search", params={"exchange": exchange, "q": "issuer"})

    assert response.status_code == 200
    body = response.json()
    assert [item["exchange"] for item in body["items"]] == [exchange]
    assert body["items"][0]["external_ref"] == f"{exchange.upper()}001"
    assert body["total"] == 1
    assert route.call_count == 1
    sent = route.calls.last.request
    assert sent.url.params["exchange"] == exchange
    assert sent.url.params["q"] == "issuer"
    assert sent.url.params["page"] == "1"
    assert sent.url.params["size"] == "20"


@respx.mock
def test_omitted_exchange_merges_every_contract_exchange(client: TestClient) -> None:
    """AC2: with no exchange the gateway searches sse/szse/bse/hkex and sums their totals."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        exchange = request.url.params["exchange"]
        seen.append(exchange)
        return httpx.Response(200, json=page(exchange, total=len(seen)))

    route = respx.get(SEARCH_URL).mock(side_effect=handler)

    response = client.get("/api/v1/issuers/search", params={"q": "issuer"})

    assert response.status_code == 200
    body = response.json()
    assert [item["exchange"] for item in body["items"]] == ["sse", "szse", "bse", "hkex"]
    assert body["total"] == 1 + 2 + 3 + 4
    assert body["unavailable_exchanges"] is None
    assert route.call_count == 4
    assert seen == ["sse", "szse", "bse", "hkex"]


@respx.mock
def test_one_upstream_502_degrades_to_partial_results(client: TestClient) -> None:
    """Edge case: a 502 from one exchange is listed in unavailable_exchanges, the rest is returned."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        exchange = request.url.params["exchange"]
        seen.append(exchange)
        if exchange == "bse":
            return httpx.Response(
                502,
                json={
                    "type": "https://nexus.local/errors/upstream_unavailable",
                    "title": "Upstream Unavailable",
                    "status": 502,
                    "code": "UPSTREAM_UNAVAILABLE",
                    "detail": "bse search: HTTP 503",
                },
            )
        return httpx.Response(200, json=page(exchange))

    respx.get(SEARCH_URL).mock(side_effect=handler)

    response = client.get("/api/v1/issuers/search", params={"q": "issuer"})

    assert response.status_code == 200
    body = response.json()
    assert [item["exchange"] for item in body["items"]] == ["sse", "szse", "hkex"]
    assert body["total"] == 3
    assert body["unavailable_exchanges"] == ["bse"]
    assert seen == ["sse", "szse", "bse", "hkex"]


@respx.mock
def test_explicit_exchange_forwards_the_ingest_502(client: TestClient) -> None:
    """An explicit exchange is not degraded: the ingest error is passed through to the caller."""
    respx.get(SEARCH_URL).mock(
        return_value=httpx.Response(
            502,
            json={
                "code": "UPSTREAM_UNAVAILABLE",
                "detail": "bse search: HTTP 503",
            },
        )
    )

    response = client.get("/api/v1/issuers/search", params={"exchange": "bse", "q": "issuer"})

    assert response.status_code == 502
    assert response.json()["code"] == "UPSTREAM_UNAVAILABLE"


@respx.mock
def test_all_upstreams_down_returns_502(client: TestClient) -> None:
    """When every exchange fails there is nothing to merge, so the upstream failure is surfaced."""
    respx.get(SEARCH_URL).mock(
        return_value=httpx.Response(502, json={"code": "UPSTREAM_UNAVAILABLE", "detail": "down"})
    )

    response = client.get("/api/v1/issuers/search", params={"q": "issuer"})

    assert response.status_code == 502
    assert response.json()["code"] == "UPSTREAM_UNAVAILABLE"
