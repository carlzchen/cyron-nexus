from fastapi.testclient import TestClient

from nexus_registry.app import create_app


def test_healthz() -> None:
    r = TestClient(create_app()).get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "registry"}
