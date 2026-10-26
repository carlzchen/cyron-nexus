"""Planner regression (final review): /openapi.json builds and the gateway serves exactly the contract's operations."""

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from nexus_gateway.app import create_app

ROOT = Path(__file__).resolve().parents[4]
METHODS = {"get", "post", "put", "patch", "delete"}


def test_openapi_json_builds() -> None:
    response = TestClient(create_app()).get("/openapi.json")
    assert response.status_code == 200
    assert response.json()["paths"]


def test_gateway_routes_equal_contract_operations() -> None:
    contract = yaml.safe_load((ROOT / "contracts/openapi.yaml").read_text(encoding="utf-8"))
    want = {
        (m, "/api/v1" + p)
        for p, ops in contract["paths"].items()
        for m, op in ops.items()
        if m in METHODS and not op.get("x-milestone")  # x-milestone: planned, implemented by a later wave
    }
    served = create_app().openapi()["paths"]
    have = {(m, p) for p, ops in served.items() for m in ops if m in METHODS and p.startswith("/api/v1")}
    assert want - have == set()
    planned = {
        (m, "/api/v1" + p) for p, ops in contract["paths"].items() for m, op in ops.items() if m in METHODS
    }
    assert have - planned == set()


def test_contract_healthz_is_served_under_api_prefix() -> None:
    response = TestClient(create_app()).get("/api/v1/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "gateway"}
