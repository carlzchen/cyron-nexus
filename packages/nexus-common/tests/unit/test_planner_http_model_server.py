"""Planner-owned regression test: model_server calls carry the service token but no principal (review fix)."""

import httpx
import pytest
import respx

from nexus_common.auth import PRINCIPAL_HEADER, SERVICE_TOKEN_HEADER
from nexus_common.config import get_settings
from nexus_common.http import client, outbound_principal


@respx.mock
def test_model_server_gets_token_not_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", "t" * 32)
    monkeypatch.setenv("NEXUS_MODEL_SERVER_URL", "http://ms.local")
    get_settings.cache_clear()
    route = respx.post("http://ms.local/embed").mock(return_value=httpx.Response(200, json={}))
    with outbound_principal("encoded-principal"), client("model_server") as c:
        c.post("/embed", json={"texts": ["a"]})
    sent = route.calls.last.request.headers
    assert sent[SERVICE_TOKEN_HEADER] == "t" * 32
    assert PRINCIPAL_HEADER not in sent
    get_settings.cache_clear()
