"""Prospectus counterparties carry only a name: resolve the A-share code by exact full name."""

import uuid

import pytest

import nexus_registry.service  # noqa: F401 — import order: service before providers (circular)
from nexus_registry.providers import akshare
from nexus_registry.service.types import EntityView


@pytest.fixture(autouse=True)
def listed_index(monkeypatch: pytest.MonkeyPatch) -> None:
    index = {akshare.normalise_company_name("华邦生命健康股份有限公司"): "002004.SZ"}
    monkeypatch.setattr(akshare, "_listed_index", lambda: index)


def entity(name: str, kind: str = "company") -> EntityView:
    return EntityView(id=uuid.uuid4(), org_id=None, kind=kind, name=name, uscc=None)


def test_full_name_resolves_to_stock_code() -> None:
    assert akshare.stock_code(entity("华邦生命健康股份有限公司")) == "002004.SZ"
    assert akshare.stock_code(entity("华邦生命健康股份有限公司 ")) == "002004.SZ"


def test_short_or_unknown_names_do_not_guess() -> None:
    assert akshare.stock_code(entity("华邦健康")) is None
    assert akshare.stock_code(entity("华邦生命健康")) is None


def test_people_are_never_looked_up_by_name() -> None:
    assert akshare.stock_code(entity("华邦生命健康股份有限公司", kind="person")) is None
