"""Rule set loading and schema validation."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from nexus_rules.service.loader import load_ruleset, merge_thresholds

REPO = Path(__file__).resolve().parents[4]
CN_IPO = REPO / "contracts/rulesets/cn_ipo.yaml"


def test_loads_the_cn_ipo_rule_set_in_yaml_order() -> None:
    rule_set = load_ruleset(CN_IPO.read_text(encoding="utf-8"))

    assert rule_set.code == "cn_ipo"
    assert rule_set.version == "1.1.0"
    assert rule_set.jurisdiction == "cn"
    assert rule_set.thresholds["shareholder_min_ratio"] == Decimal("0.05")
    assert rule_set.thresholds["newly_established_months"] == Decimal("12")
    assert rule_set.thresholds["new_customer_min_share"] == Decimal("0.05")
    assert rule_set.thresholds["deregistered_lookback_years"] == Decimal("3")
    assert rule_set.thresholds["former_employee_lookback_years"] == Decimal("5")
    assert [rule.id for rule in rule_set.rules] == [
        "CN-01",
        "CN-02",
        "CN-03",
        "CN-04",
        "CN-05",
        "CN-06",
        "CN-07",
        "CN-08",
        "CN-09",
        "CN-10",
        "CN-11",
    ]
    cn01 = rule_set.rule("CN-01")
    assert cn01.executor == "path"
    assert cn01.params["sources"] == "issuer_side"
    assert cn01.params["targets"] == "counterparties"
    assert cn01.params["max_hops"] == 3
    assert cn01.requires_all == ("shareholder", "officer")
    assert cn01.requires_any == ("top_customer", "top_supplier")
    assert rule_set.rule("CN-09").allow_empty == ("concert_party",)

    cn05 = rule_set.rule("CN-05")
    assert cn05.executor == "counterparty_condition"
    assert cn05.requires_all == ("registry:basic", "registry:change_record")
    assert cn05.params["check"] == "deregistered_after_transaction"
    assert rule_set.rule("CN-06").params["check"] == "newly_established"
    assert rule_set.rule("CN-07").params["check"] == "former_employee"


def test_rejects_schema_violations() -> None:
    definition = """
code: cn_ipo
version: 1.0.0
jurisdiction: cn
rules:
  - id: CN-01
    title: 缺少 executor 之外的必填项
    explanation: "x"
    severity: high
    sac_refs: []
    executor: not_an_executor
    params: {}
    requires_all: []
"""
    with pytest.raises(ValueError, match="invalid ruleset"):
        load_ruleset(definition)


def test_rejects_malformed_yaml() -> None:
    with pytest.raises(ValueError, match="invalid ruleset YAML"):
        load_ruleset("rules: [unclosed")


def test_rejects_non_mapping_document() -> None:
    with pytest.raises(ValueError, match="document must be a mapping"):
        load_ruleset("- just\n- a list\n")


def test_sha256_is_stable_for_the_same_definition() -> None:
    text = CN_IPO.read_text(encoding="utf-8")
    assert load_ruleset(text).sha256 == load_ruleset(text).sha256


def test_threshold_overrides_replace_rule_set_thresholds() -> None:
    rule_set = load_ruleset(CN_IPO.read_text(encoding="utf-8"))
    merged = merge_thresholds(rule_set, {"shareholder_min_ratio": "0.03"})

    assert merged["shareholder_min_ratio"] == Decimal("0.03")
    assert rule_set.thresholds["shareholder_min_ratio"] == Decimal("0.05")
