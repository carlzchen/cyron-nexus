"""Planner regression: the shared ErrorCode alias must equal the contract enum (wave 3 review, X13)."""

from pathlib import Path
from typing import get_args

import yaml

from nexus_common.errors import ErrorCode, NexusError
from nexus_common.projects import ALLOWED

ROOT = Path(__file__).resolve().parents[4]


def test_error_codes_match_contract() -> None:
    spec = yaml.safe_load((ROOT / "contracts/openapi.yaml").read_text(encoding="utf-8"))
    assert set(get_args(ErrorCode)) == set(spec["components"]["schemas"]["ErrorCode"]["enum"])


def test_new_codes_have_contract_statuses() -> None:
    assert NexusError("SELF_REVIEW_FORBIDDEN").status == 409
    assert NexusError("RULES_RERUNNING").status == 409
    assert NexusError("RULE_RUN_NOT_FOUND").status == 404
    assert NexusError("MEMBER_NOT_FOUND").status == 404


def test_reviewing_project_can_be_cancelled_to_partial() -> None:
    assert "partial" in ALLOWED["reviewing"]
