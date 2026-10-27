"""Real-data acceptance: HK projects must run hk_14a then hk_cornerstone (latest-run check relies on the order)."""

import uuid

import pytest

from nexus_agent.service import runs


@pytest.mark.parametrize(
    ("scenario", "private", "expected"),
    [
        ("hk_ipo", False, ["hk_14a", "hk_cornerstone"]),
        ("cn_ipo", False, ["cn_ipo"]),
        ("cn_ipo", True, ["cn_ipo", "cn_private"]),
        ("unknown", False, ["cn_ipo"]),
    ],
)
def test_rule_set_codes(
    monkeypatch: pytest.MonkeyPatch, scenario: str, private: bool, expected: list[str]
) -> None:
    monkeypatch.setattr(runs, "has_private_documents", lambda session, project_id: private)
    assert runs.rule_set_codes(object(), uuid.uuid4(), scenario) == expected
