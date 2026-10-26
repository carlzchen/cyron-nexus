from fastapi.testclient import TestClient

from nexus_vault.app import create_app


def test_healthz() -> None:
    r = TestClient(create_app()).get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "vault"}


def test_internal_write_routes_match_contract() -> None:
    """Only write endpoints: reads are served by the gateway through the repository (A6)."""
    schema = create_app().openapi()
    operations = {
        operation["operationId"]
        for path in schema["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    }
    assert {
        "vaultCreateUploadBatch",
        "vaultProposeBankImport",
        "vaultConfirmBankImport",
        "vaultPurgeExpired",
    } <= operations
