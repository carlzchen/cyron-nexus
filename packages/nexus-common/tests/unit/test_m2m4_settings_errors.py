"""T31: M2–M4 settings defaults / fail-closed validation and the contract ErrorCode sync."""

from __future__ import annotations

import os
from pathlib import Path
from typing import get_args

import pytest
import yaml

from nexus_common.config import Settings
from nexus_common.errors import ErrorCode, NexusError

ROOT = Path(__file__).resolve().parents[4]

NEW_M2M4_CODES = {
    "EXPORT_NOT_FOUND",
    "EXPORT_NOT_READY",
    "TEMPLATE_NOT_FOUND",
    "TEMPLATE_INVALID",
    "UPLOAD_NOT_FOUND",
    "UNSUPPORTED_FILE_TYPE",
    "FILE_TOO_LARGE",
    "BANK_IMPORT_NOT_FOUND",
    "BANK_MAPPING_NOT_FOUND",
    "INVALID_BANK_MAPPING",
    "INVALID_BANK_IMPORT_STATE",
    "QA_SESSION_NOT_FOUND",
    "MODEL_VERSION_NOT_FOUND",
    "MODEL_UNAVAILABLE",
    "EVAL_RUN_NOT_FOUND",
    "EVAL_RUNNING",
    "REVIEW_INCOMPLETE",
    "CONFIG_KEY_UNKNOWN",
}

# 413 / 415 / 409 / 503 additions required by the M2–M4 error table.
NEW_CODE_STATUSES = {
    "EXPORT_NOT_FOUND": 404,
    "EXPORT_NOT_READY": 409,
    "TEMPLATE_NOT_FOUND": 404,
    "TEMPLATE_INVALID": 422,
    "UPLOAD_NOT_FOUND": 404,
    "UNSUPPORTED_FILE_TYPE": 415,
    "FILE_TOO_LARGE": 413,
    "BANK_IMPORT_NOT_FOUND": 404,
    "BANK_MAPPING_NOT_FOUND": 404,
    "INVALID_BANK_MAPPING": 422,
    "INVALID_BANK_IMPORT_STATE": 409,
    "QA_SESSION_NOT_FOUND": 404,
    "MODEL_VERSION_NOT_FOUND": 404,
    "MODEL_UNAVAILABLE": 503,
    "EVAL_RUN_NOT_FOUND": 404,
    "EVAL_RUNNING": 409,
    "REVIEW_INCOMPLETE": 409,
    "CONFIG_KEY_UNKNOWN": 422,
}


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from zero NEXUS_* variables (the harness only keeps NEXUS_ENV=test)."""
    for key in list(os.environ):
        if key.startswith("NEXUS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NEXUS_ENV", "test")


def test_new_settings_have_defaults(clean_env: None) -> None:
    """AC3: Settings() works with no NEXUS_* variables and every M2–M4 field has a default."""
    settings = Settings(_env_file=None)

    assert settings.opa_url == "http://localhost:8181"
    assert settings.nacos_url == "http://localhost:8848"
    assert settings.nacos_username == "nacos"
    assert settings.nacos_password.get_secret_value() == ""
    assert settings.nacos_namespace == "public"
    assert settings.degrade_poll_interval_s == 30
    assert settings.vllm_model == "qwen3-1.7b-4bit"
    assert settings.local_model_required is False
    assert settings.akshare_enabled is True
    assert settings.export_max_bytes == 524288000
    assert settings.private_max_upload_bytes == 104857600
    assert settings.upload_max_files == 20
    assert settings.ocr_confidence_threshold == 0.80
    assert settings.qcc_rate_per_min == 20


def test_new_settings_read_nexus_env(clean_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_OPA_URL", "http://opa:8181")
    monkeypatch.setenv("NEXUS_UPLOAD_MAX_FILES", "5")
    monkeypatch.setenv("NEXUS_OCR_CONFIDENCE_THRESHOLD", "0.9")

    settings = Settings(_env_file=None)

    assert settings.opa_url == "http://opa:8181"
    assert settings.upload_max_files == 5
    assert settings.ocr_confidence_threshold == 0.9


def test_prod_oidc_without_opa_url_refuses_to_start(clean_env: None) -> None:
    """AC3: prod + oidc requires a decision point; an empty opa_url must abort startup."""
    with pytest.raises(ValueError, match="NEXUS_OPA_URL"):
        Settings(
            _env_file=None,
            env="prod",
            auth_mode="oidc",
            opa_url="",
            service_token="s" * 32,
        )

    Settings(
        _env_file=None,
        env="prod",
        auth_mode="oidc",
        opa_url="http://opa:8181",
        service_token="s" * 32,
    )


def test_error_code_enum_matches_contract() -> None:
    """AC2: ErrorCode equals contracts/openapi.yaml#/components/schemas/ErrorCode."""
    spec = yaml.safe_load((ROOT / "contracts/openapi.yaml").read_text(encoding="utf-8"))
    contract = set(spec["components"]["schemas"]["ErrorCode"]["enum"])

    assert set(get_args(ErrorCode)) == contract
    assert NEW_M2M4_CODES <= set(get_args(ErrorCode))
    assert len(NEW_M2M4_CODES) == 18


def test_new_error_codes_map_to_contract_statuses() -> None:
    """AC2: 413/415/409/503 (and the *_NOT_FOUND 404s) are wired for the new codes."""
    for code, expected_status in NEW_CODE_STATUSES.items():
        assert NexusError(code).status == expected_status, code
    assert {NEW_CODE_STATUSES["FILE_TOO_LARGE"], NEW_CODE_STATUSES["UNSUPPORTED_FILE_TYPE"]} == {413, 415}
    assert NEW_CODE_STATUSES["MODEL_UNAVAILABLE"] == 503
    assert NEW_CODE_STATUSES["EXPORT_NOT_READY"] == 409
    assert NEW_CODE_STATUSES["REVIEW_INCOMPLETE"] == 409
