"""Sanctions screening: exact (CJK + Latin), fuzzy Latin only, non-party schemas ignored."""

import csv
from pathlib import Path

import pytest

from nexus_agent.service import screening
from nexus_agent.service.screening import Subject

HEADER = ["id", "schema", "name", "aliases", "countries", "dataset"]
ROWS = [
    [
        "NK-1",
        "Organization",
        "Myanmar Yatai International Holding Group Co., LTD.",
        "Yatai New City",
        "mm",
        "US OFAC SDN",
    ],
    ["NK-2", "Company", "某某科技有限公司", "", "cn", "CN MOFCOM Unreliable Entity List"],
    ["NK-3", "Vessel", "Acme Trading Company", "", "", "EU"],
]


@pytest.fixture
def sanctions_csv(tmp_path: Path) -> Path:
    path = tmp_path / "targets.simple.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        writer.writerows(ROWS)
    return path


def test_exact_cjk_and_fuzzy_latin_matches(sanctions_csv: Path) -> None:
    result = screening.screen(
        [
            Subject("某某科技股份有限公司", "主要客户"),
            Subject("MYANMAR YATAI INTERNATIONAL HOLDINGS GROUP", "供应商"),
            Subject("北京颖泰嘉和生物科技股份有限公司", "发行人"),
        ],
        path=sanctions_csv,
    )
    found = {match.subject.name: match for match in result.matches}
    assert found["某某科技股份有限公司"].score == 100
    assert found["某某科技股份有限公司"].datasets == "CN MOFCOM Unreliable Entity List"
    assert found["MYANMAR YATAI INTERNATIONAL HOLDINGS GROUP"].score >= 92
    assert "北京颖泰嘉和生物科技股份有限公司" not in found
    assert result.screened == 3


def test_vessels_are_not_parties(sanctions_csv: Path) -> None:
    assert screening.screen([Subject("Acme Trading Company", "客户")], path=sanctions_csv).matches == ()


def test_missing_list_without_cache_is_unavailable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nexus_common.config import get_settings

    monkeypatch.setenv("NEXUS_SCREENING_CACHE_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("NEXUS_SCREENING_URL", "http://127.0.0.1:1/targets.simple.csv")
    get_settings.cache_clear()
    try:
        with pytest.raises(screening.ScreeningUnavailable):
            screening.list_path()
    finally:
        get_settings.cache_clear()
