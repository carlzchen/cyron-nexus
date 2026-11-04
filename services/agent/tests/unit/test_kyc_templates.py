"""wolfsberg_kyc / big4_kyc: mapping-bound facts and rules, never "未发现" without data."""

import uuid

import pytest

from nexus_agent.service import exports
from nexus_agent.service.exports import BuildContext, FlagView
from nexus_agent.templates import TEMPLATES
from nexus_agent.templates.mapping import load_mapping


def _item(template: str, code: str):
    mapping = load_mapping(TEMPLATES[template].mapping_path)
    return next(item for item in mapping.items if item.code == code)


def _flag(rule_id: str, outcome: str = "hit") -> FlagView:
    return FlagView(
        id=uuid.uuid4(), rule_id=rule_id, outcome=outcome, review_status="confirmed", summary="甲 → 乙"
    )


@pytest.mark.parametrize("template", ["wolfsberg_kyc", "big4_kyc"])
def test_kyc_templates_are_builtin_and_selectable(template: str) -> None:
    mapping = load_mapping(TEMPLATES[template].mapping_path)
    assert mapping.kind == template
    assert any(item.code == "ubo-owners" for item in mapping.items)


def test_rule_section_with_all_rules_insufficient_is_a_gap_not_a_finding() -> None:
    item = _item("wolfsberg_kyc", "wb-funds")
    ctx = BuildContext(
        confirmed_flags=tuple(_flag(rule, "data_insufficient") for rule in item.rules),
        insufficient_rules=frozenset(item.rules),
        rule_set_versions={"cn_ipo": "1.1.0", "cn_private": "1.0.0"},
    )
    outcome = exports._build_item(item, ctx, uuid.uuid4())
    assert outcome.status == "manual_required"
    assert "数据不足" in outcome.reason


def test_rule_section_whose_rule_set_never_ran_is_not_reported_as_not_found() -> None:
    item = _item("wolfsberg_kyc", "wb-funds")
    outcome = exports._build_item(item, BuildContext(rule_set_versions={"cn_ipo": "1.1.0"}), uuid.uuid4())
    assert outcome.status == "manual_required"
    assert "未运行" in outcome.reason


def test_summary_lists_hits_and_names_rules_without_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exports, "_narrative", lambda *_args, **_kwargs: ("", 0, []))
    item = _item("big4_kyc", "b4-summary")
    ctx = BuildContext(
        confirmed_flags=(_flag("CN-10"), _flag("CN-01", "data_insufficient")),
        insufficient_rules=frozenset({"CN-01"}),
        rule_set_versions={"cn_ipo": "1.1.0"},
    )
    outcome = exports._build_item(item, ctx, uuid.uuid4())
    assert outcome.status == "generated"
    assert "CN-10" in outcome.body
    assert "CN-01" not in outcome.body
