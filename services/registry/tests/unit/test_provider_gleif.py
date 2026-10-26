"""GLEIF provider unit tests (T38 AC1–AC4 and edge cases).

HTTP is mocked with respx and the positive bodies are the four real responses
recorded on 2026-10-26 in ``tests/fixtures/gleif``. Negative cases use a minimal
synthetic record where one field is changed, so the recorded files stay untouched.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nexus_common.errors import TransientError
from nexus_registry import service as _registry_service  # noqa: F401  # breaks providers <-> lookup cycle
from nexus_registry.providers.gleif import (
    GLEIF_API_BASE,
    GleifProvider,
    is_valid_lei,
    normalize_name_key,
)
from nexus_registry.service.store import validate_payload
from nexus_registry.service.types import EntityView

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "gleif"
NESTLE_LEI = "549300ZHRXVJK0XLDL63"
DIRECT_PARENT_LEI = "549300CJIDHZBCKJ7T95"
ULTIMATE_PARENT_LEI = "KY37LUS27QQX7BB93L28"
RELATED_NOT_FOUND = {
    "errors": [
        {
            "status": "404",
            "title": "Resource not found",
            "detail": "Related resource not found",
        }
    ]
}


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def entity(*, name: str = "NESTLÉ OPERATIONAL SERVICES WORLDWIDE SA", lei: str | None = None) -> EntityView:
    attrs: dict[str, Any] = {"lei": lei} if lei is not None else {}
    return EntityView(
        id=uuid.uuid4(),
        org_id=None,
        kind="company",
        name=name,
        uscc=None,
        attrs=attrs,
    )


def record_body(name: str, lei: str) -> dict[str, Any]:
    """A minimal GLEIF record; only the fields the provider reads are synthetic."""
    return {
        "type": "lei-records",
        "id": lei,
        "attributes": {
            "lei": lei,
            "entity": {
                "legalName": {"name": name, "language": "zh"},
                "otherNames": [],
                "transliteratedOtherNames": [],
                "legalAddress": {
                    "language": "zh",
                    "addressLines": ["示例路 1 号"],
                    "addressNumber": None,
                    "addressNumberWithinBuilding": None,
                    "mailRouting": None,
                    "city": "上海",
                    "region": "CN-SH",
                    "postalCode": "200000",
                    "country": "CN",
                },
                "jurisdiction": "CN",
                "status": "ACTIVE",
                "creationDate": "2010-01-01T00:00:00Z",
            },
        },
    }


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.fixture
def provider(http: httpx.Client) -> GleifProvider:
    return GleifProvider(client=http)


# -- AC1: basic + direct/ultimate parents from the four recorded responses ----------------


@respx.mock
def test_basic_and_parents(provider: GleifProvider) -> None:
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}").mock(
        return_value=httpx.Response(200, json=load_fixture("real_lei_549300ZHRXVJK0XLDL63.json"))
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}/direct-parent").mock(
        return_value=httpx.Response(200, json=load_fixture("real_direct_parent_549300ZHRXVJK0XLDL63.json"))
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}/ultimate-parent").mock(
        return_value=httpx.Response(200, json=load_fixture("real_ultimate_parent_549300ZHRXVJK0XLDL63.json"))
    )

    result = provider.lookup(entity(lei=NESTLE_LEI), {"basic", "parent"})

    assert isinstance(result, list)
    assert len(result) == 3
    assert [draft.fact_kind for draft in result] == ["basic", "parent", "parent"]
    assert result.skipped == []

    basic, direct, ultimate = result
    assert basic.provider == "gleif"
    assert basic.payload["name"] == "NESTLÉ OPERATIONAL SERVICES WORLDWIDE SA"
    assert basic.payload["status"] == "active"
    assert basic.payload["status_text"] == "ACTIVE"
    assert "VEVEY" in basic.payload["registered_address"]
    assert basic.payload["established_on"] == "2005-06-30"
    assert basic.lei == NESTLE_LEI
    assert basic.jurisdiction == "CH"

    assert direct.payload == {
        "parent_name": "SOCIÉTÉ DES PRODUITS NESTLÉ S.A.",
        "relation": "direct",
        "parent_lei": DIRECT_PARENT_LEI,
    }
    assert ultimate.payload == {
        "parent_name": "NESTLÉ S.A.",
        "relation": "ultimate",
        "parent_lei": ULTIMATE_PARENT_LEI,
    }

    for draft in result:
        assert draft.queried_at + timedelta(days=30) == draft.valid_until
        # Payloads must satisfy contracts/types/registry.schema.json before anyone writes them.
        validate_payload(draft.fact_kind, draft.payload)

    assert [call.operation for call in result.calls] == [
        "lei-records",
        "direct-parent",
        "ultimate-parent",
    ]
    assert all(call.outcome == "ok" for call in result.calls)


@respx.mock
def test_basic_and_parents_from_name_search(provider: GleifProvider) -> None:
    """AC1 without a stored LEI: all four recorded responses are used, still yielding 3 drafts."""
    respx.get(f"{GLEIF_API_BASE}/lei-records").mock(
        return_value=httpx.Response(200, json=load_fixture("real_search_fulltext_nestle.json"))
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}").mock(
        return_value=httpx.Response(200, json=load_fixture("real_lei_549300ZHRXVJK0XLDL63.json"))
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}/direct-parent").mock(
        return_value=httpx.Response(200, json=load_fixture("real_direct_parent_549300ZHRXVJK0XLDL63.json"))
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}/ultimate-parent").mock(
        return_value=httpx.Response(200, json=load_fixture("real_ultimate_parent_549300ZHRXVJK0XLDL63.json"))
    )

    result = provider.lookup(entity(name="NESTLÉ OPERATIONAL SERVICES WORLDWIDE SA"), {"basic", "parent"})

    assert [draft.fact_kind for draft in result] == ["basic", "parent", "parent"]
    assert result[1].payload["parent_lei"] == DIRECT_PARENT_LEI
    assert result[2].payload["parent_lei"] == ULTIMATE_PARENT_LEI
    assert [call.operation for call in result.calls] == [
        "search",
        "lei-records",
        "direct-parent",
        "ultimate-parent",
    ]


@respx.mock
def test_search_exact_name_resolves_lei(provider: GleifProvider) -> None:
    search = respx.get(f"{GLEIF_API_BASE}/lei-records").mock(
        return_value=httpx.Response(200, json=load_fixture("real_search_fulltext_nestle.json"))
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}").mock(
        return_value=httpx.Response(200, json=load_fixture("real_lei_549300ZHRXVJK0XLDL63.json"))
    )

    result = provider.lookup(entity(name="NESTLÉ OPERATIONAL SERVICES WORLDWIDE SA"), {"basic"})

    assert len(result) == 1
    assert result[0].lei == NESTLE_LEI
    assert search.called
    request = search.calls[0].request
    assert request.url.params["filter[fulltext]"] == "NESTLÉ OPERATIONAL SERVICES WORLDWIDE SA"
    assert request.url.params["page[size]"] == "10"


@respx.mock
def test_fetch_is_provider_protocol_compatible(provider: GleifProvider) -> None:
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}").mock(
        return_value=httpx.Response(200, json=load_fixture("real_lei_549300ZHRXVJK0XLDL63.json"))
    )

    payload = provider.fetch(entity=entity(lei=NESTLE_LEI), fact_kind="basic", session=None)  # type: ignore[arg-type]

    assert payload is not None
    assert payload["name"] == "NESTLÉ OPERATIONAL SERVICES WORLDWIDE SA"


# -- AC2: no LEI and no exact name match -------------------------------------------------


@respx.mock
def test_name_must_match_exactly(provider: GleifProvider) -> None:
    search = respx.get(f"{GLEIF_API_BASE}/lei-records").mock(
        return_value=httpx.Response(200, json=load_fixture("real_search_fulltext_nestle.json"))
    )

    result = provider.lookup(entity(name="Nestle"), {"basic", "parent"})

    assert list(result) == []
    assert result.calls[0].operation == "search"
    assert result.calls[0].outcome == "ok"
    assert len(search.calls) == 1
    skip = result.skipped[0]
    assert skip.provider == "gleif"
    assert skip.reason == "not_applicable"
    assert skip.detail is not None
    assert "6" in skip.detail


# -- AC3: 404 "Related resource not found" means no parent data, not an error -------------


@respx.mock
def test_no_parent_is_not_applicable(provider: GleifProvider) -> None:
    direct = respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}/direct-parent").mock(
        return_value=httpx.Response(404, json=RELATED_NOT_FOUND)
    )
    ultimate = respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}/ultimate-parent").mock(
        return_value=httpx.Response(404, json=RELATED_NOT_FOUND)
    )

    result = provider.lookup(entity(lei=NESTLE_LEI), {"parent"})

    assert list(result) == []
    assert result.skipped[0].reason == "not_applicable"
    assert len(direct.calls) == 1
    assert len(ultimate.calls) == 1
    assert [call.operation for call in result.calls] == ["direct-parent", "ultimate-parent"]
    assert all(call.outcome == "ok" for call in result.calls)
    assert all(call.status_code == 404 for call in result.calls)
    assert result.provider_calls == result.calls


# -- AC4: retryable upstream failures are not swallowed ----------------------------------


@pytest.mark.parametrize("status", [429, 500, 503])
@respx.mock
def test_transient_status_raises(provider: GleifProvider, status: int) -> None:
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}").mock(return_value=httpx.Response(status))

    with pytest.raises(TransientError):
        provider.lookup(entity(lei=NESTLE_LEI), {"basic"})


@respx.mock
def test_network_error_raises_transient(provider: GleifProvider) -> None:
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}").mock(
        side_effect=httpx.ConnectError("connection refused")
    )

    with pytest.raises(TransientError):
        provider.lookup(entity(lei=NESTLE_LEI), {"basic"})


# -- Edge cases --------------------------------------------------------------------------


@respx.mock
def test_invalid_lei_skipped(provider: GleifProvider) -> None:
    # Same LEI with the last check digit changed: shape is right, checksum is not.
    invalid = "549300ZHRXVJK0XLDL64"
    assert not is_valid_lei(invalid)

    result = provider.lookup(entity(lei=invalid), {"basic", "parent"})

    assert list(result) == []
    assert result.skipped[0].reason == "not_applicable"
    assert "LEI" in (result.skipped[0].detail or "")
    assert len(respx.calls) == 0


@respx.mock
def test_self_parent_ignored(provider: GleifProvider) -> None:
    # The direct-parent endpoint points back at the entity itself; only the ultimate parent remains.
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}/direct-parent").mock(
        return_value=httpx.Response(200, json=load_fixture("real_lei_549300ZHRXVJK0XLDL63.json"))
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{NESTLE_LEI}/ultimate-parent").mock(
        return_value=httpx.Response(200, json=load_fixture("real_ultimate_parent_549300ZHRXVJK0XLDL63.json"))
    )

    result = provider.lookup(entity(lei=NESTLE_LEI), {"parent"})

    assert len(result) == 1
    assert result[0].payload["relation"] == "ultimate"
    assert result[0].payload["parent_lei"] == ULTIMATE_PARENT_LEI
    assert all(draft.payload.get("relation") != "direct" for draft in result)


@respx.mock
def test_name_normalization_fullwidth_brackets(provider: GleifProvider) -> None:
    lei = NESTLE_LEI
    candidate = record_body("耐克中国体育有限公司", lei)
    respx.get(f"{GLEIF_API_BASE}/lei-records").mock(
        return_value=httpx.Response(200, json={"data": [candidate]})
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{lei}").mock(
        return_value=httpx.Response(200, json={"data": candidate})
    )

    # Full-width brackets are optional: NFKC folds the width and the remaining bracket
    # characters are ignored.
    result = provider.lookup(entity(name="耐克（中国）体育有限公司"), {"basic"})

    assert len(result) == 1
    assert result[0].payload["name"] == "耐克中国体育有限公司"
    assert normalize_name_key("耐克（中国）体育有限公司") == normalize_name_key("耐克中国体育有限公司")


@respx.mock
def test_name_normalization_traditional_chinese(provider: GleifProvider) -> None:
    lei = NESTLE_LEI
    candidate = record_body("华为技术有限公司", lei)
    respx.get(f"{GLEIF_API_BASE}/lei-records").mock(
        return_value=httpx.Response(200, json={"data": [candidate]})
    )
    respx.get(f"{GLEIF_API_BASE}/lei-records/{lei}").mock(
        return_value=httpx.Response(200, json={"data": candidate})
    )

    result = provider.lookup(entity(name="華為技術有限公司"), {"basic"})

    assert len(result) == 1
    assert result[0].payload["name"] == "华为技术有限公司"


@respx.mock
def test_english_and_chinese_names_not_merged(provider: GleifProvider) -> None:
    lei = NESTLE_LEI
    candidate = record_body("HUAWEI TECHNOLOGIES CO., LTD.", lei)
    respx.get(f"{GLEIF_API_BASE}/lei-records").mock(
        return_value=httpx.Response(200, json={"data": [candidate]})
    )

    result = provider.lookup(entity(name="华为技术有限公司"), {"basic"})

    assert list(result) == []
    assert result.skipped[0].reason == "not_applicable"
    assert "1" in (result.skipped[0].detail or "")


# -- Misc -------------------------------------------------------------------------------


def test_provider_metadata(provider: GleifProvider) -> None:
    assert provider.name == "gleif"
    assert provider.available() is True
    assert provider.skip_reason(private_entity=True, env="prod") == "private_entity"
    assert provider.skip_reason(private_entity=False, env="prod") is None
