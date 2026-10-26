"""Schema and integrity tests for the versioned evaluation datasets (T40).

`eval/datasets/<suite>/<version>/` is the single source of truth for E1–E10. The
evaluation harness (T61) and the eval panel read it, so every checked-in version
must satisfy the same contract:

- ``cases.jsonl``: one JSON object per line with ``case_key``/``input``/``expected``/
  ``negative``/``tags`` (plus optional ``pending``/``note``).
- ``meta.json``: suite/version bookkeeping plus the exact case counts, the company
  scope used for the train/eval split, the public sources and an honest statement
  about synthetic vs. real data.

The tests never touch the network: public source URLs are recorded but not fetched
(url liveness is the user's concern, not CI's).
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

DATASETS = Path(__file__).resolve().parents[1] / "datasets"
SUITES = [f"E{i}" for i in range(1, 11)]
VERSION_PATTERN = re.compile(r"^\d{4}-\d{2}$")
CASE_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ID_CARD_PATTERN = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
PHONE_PATTERN = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")

CASE_REQUIRED = {"case_key", "input", "expected", "negative", "tags"}
CASE_ALLOWED = CASE_REQUIRED | {"pending", "note"}
META_REQUIRED = {
    "suite",
    "version",
    "status",
    "case_count",
    "annotated_case_count",
    "pending_case_count",
    "positive_count",
    "negative_count",
    "scored_positive_count",
    "scored_negative_count",
    "company_scope",
    "source",
    "license",
    "curator",
    "note",
    "synthetic",
    "metrics",
}
COUNT_FIELDS = (
    "case_count",
    "annotated_case_count",
    "pending_case_count",
    "positive_count",
    "negative_count",
    "scored_positive_count",
    "scored_negative_count",
)
FORBIDDEN_KEYS = (
    "id_card",
    "idcard",
    "passport",
    "phone",
    "mobile",
    "bank_account",
    "account_number",
    "身份证",
    "身份證",
    "护照",
    "護照",
)
FORBIDDEN_VALUES = (
    "身份證號",
    "身份证号",
    "護照號",
    "护照号",
    "手機號碼",
    "手机号码",
    "銀行賬號",
    "银行账号",
)


def check(condition: bool, message: str) -> None:
    """Raise a readable AssertionError for schema violations (shared by tests and fixtures)."""
    if not condition:
        raise AssertionError(message)


# --------------------------------------------------------------------------- loading


def suite_versions() -> list[tuple[str, str, Path]]:
    """Every checked-in ``<suite>/<version>`` directory, suite order E1..E10."""
    found: list[tuple[str, str, Path]] = []
    for suite in SUITES:
        suite_dir = DATASETS / suite
        if not suite_dir.is_dir():
            continue
        for version_dir in sorted(path for path in suite_dir.iterdir() if path.is_dir()):
            found.append((suite, version_dir.name, version_dir))
    return found


VERSIONS = suite_versions()
VERSION_IDS = [f"{suite}-{version}" for suite, version, _ in VERSIONS]


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        check(bool(line.strip()), f"{path}:{lineno}: blank lines are not JSON objects")
        try:
            case = json.loads(line)
        except json.JSONDecodeError as exc:  # pragma: no cover - message wording only
            raise AssertionError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
        check(isinstance(case, dict), f"{path}:{lineno}: a case must be a JSON object")
        cases.append(case)
    return cases


def load_suite(suite: str, version: str = "2026-10") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    directory = DATASETS / suite / version
    meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    return meta, load_cases(directory / "cases.jsonl")


# --------------------------------------------------------------------------- schema


def case_counts(cases: list[dict[str, Any]]) -> dict[str, int]:
    pending = [case for case in cases if case.get("pending", False)]
    annotated = [case for case in cases if not case.get("pending", False)]
    return {
        "case_count": len(cases),
        "annotated_case_count": len(annotated),
        "pending_case_count": len(pending),
        "positive_count": sum(1 for case in cases if not case["negative"]),
        "negative_count": sum(1 for case in cases if case["negative"]),
        "scored_positive_count": sum(1 for case in annotated if not case["negative"]),
        "scored_negative_count": sum(1 for case in annotated if case["negative"]),
    }


def validate_case(case: dict[str, Any], where: str) -> None:
    missing = CASE_REQUIRED - set(case)
    unexpected = set(case) - CASE_ALLOWED
    check(not missing, f"{where}: missing keys {sorted(missing)}")
    check(not unexpected, f"{where}: unexpected keys {sorted(unexpected)}")

    key = case["case_key"]
    check(isinstance(key, str), f"{where}: case_key must be a string")
    check(bool(CASE_KEY_PATTERN.fullmatch(key)), f"{where}: invalid case_key {key!r}")
    check(isinstance(case["input"], dict), f"{where}: input must be an object")
    check(bool(case["input"]), f"{where}: input must not be empty")
    check(type(case["negative"]) is bool, f"{where}: negative must be a boolean")

    tags = case["tags"]
    check(isinstance(tags, list), f"{where}: tags must be a list")
    check(bool(tags), f"{where}: tags must not be empty")
    check(all(isinstance(tag, str) and tag for tag in tags), f"{where}: tags must be non-empty strings")
    check(len(set(tags)) == len(tags), f"{where}: tags must be unique")

    pending = case.get("pending", False)
    check(type(pending) is bool, f"{where}: pending must be a boolean")
    if pending:
        check(case["expected"] is None, f"{where}: a pending case must not carry a fake expected value")
    else:
        check(isinstance(case["expected"], dict), f"{where}: expected must be an object")
        check(bool(case["expected"]), f"{where}: expected must not be empty")


def validate_meta(meta: dict[str, Any], where: str) -> None:
    missing = META_REQUIRED - set(meta)
    check(not missing, f"{where}: missing keys {sorted(missing)}")
    check(meta["suite"] in SUITES, f"{where}: unknown suite {meta['suite']!r}")
    check(isinstance(meta["version"], str), f"{where}: version must be a string")
    check(bool(VERSION_PATTERN.fullmatch(meta["version"])), f"{where}: version must look like YYYY-MM")
    check(meta["status"] in {"ready", "pending"}, f"{where}: status must be ready/pending")
    for field in COUNT_FIELDS:
        check(type(meta[field]) is int, f"{where}: {field} must be an int")
        check(meta[field] >= 0, f"{where}: {field} must be non-negative")

    scope = meta["company_scope"]
    check(isinstance(scope, list), f"{where}: company_scope must be a list")
    check(
        all(isinstance(item, str) and item for item in scope),
        f"{where}: company keys must be non-empty strings",
    )
    check(len(set(scope)) == len(scope), f"{where}: company_scope must not contain duplicates")

    source = meta["source"]
    check(isinstance(source, dict), f"{where}: source must be an object")
    for field in ("kind", "description", "retrieved_at"):
        value = source.get(field)
        check(isinstance(value, str), f"{where}: source.{field} must be a string")
        check(bool(value.strip()), f"{where}: source.{field} is required")
    items = source.get("items")
    check(isinstance(items, list), f"{where}: source.items must be a list")
    check(bool(items), f"{where}: source.items must list where the data came from")
    for index, item in enumerate(items):
        check(isinstance(item, dict), f"{where}: source.items[{index}] must be an object")
        name = item.get("name")
        check(isinstance(name, str), f"{where}: source.items[{index}].name must be a string")
        check(bool(name.strip()), f"{where}: source.items[{index}].name is required")
        anchors = [item.get(field) for field in ("url", "path", "request", "retrieval")]
        check(
            any(isinstance(anchor, str) and anchor for anchor in anchors),
            f"{where}: source.items[{index}] needs a url/path/request/retrieval",
        )
        if "url" in item:
            url = item["url"]
            check(isinstance(url, str), f"{where}: source.items[{index}].url must be a string")
            check(
                url.startswith(("http://", "https://")),
                f"{where}: source.items[{index}].url must be absolute",
            )

    for field in ("license", "curator", "note"):
        value = meta[field]
        check(isinstance(value, str) and bool(value.strip()), f"{where}: {field} is required")

    metrics = meta["metrics"]
    check(isinstance(metrics, list), f"{where}: metrics must be a list")
    check(all(isinstance(metric, str) and metric for metric in metrics), f"{where}: metrics must be names")

    synthetic = meta["synthetic"]
    check(isinstance(synthetic, dict), f"{where}: synthetic must be an object")
    check(
        synthetic.get("is_synthetic") in {True, False, "partial"}, f"{where}: synthetic.is_synthetic invalid"
    )
    provenance = synthetic.get("how_obtained")
    check(
        isinstance(provenance, str) and bool(provenance.strip()), f"{where}: synthetic.how_obtained required"
    )
    if meta["suite"] == "E9" and synthetic["is_synthetic"] is True:
        seed = synthetic.get("seed")
        check(
            type(seed) is int, f"{where}: E9 references T35 synthetic data and must record the generator seed"
        )
        check(seed >= 0, f"{where}: E9 generator seed must be non-negative")
        check(bool(synthetic.get("generator")), f"{where}: E9 must record the generator path")
        check(bool(synthetic.get("manifest")), f"{where}: E9 must record the T35 manifest path")

    if "config" in meta:
        check(isinstance(meta["config"], dict), f"{where}: config must be an object")


def validate_counts(meta: dict[str, Any], cases: list[dict[str, Any]], where: str) -> None:
    expected = case_counts(cases)
    for field in COUNT_FIELDS:
        check(
            meta[field] == expected[field],
            f"{where}: {field}={meta[field]} but cases.jsonl implies {expected[field]}",
        )
    status = "ready" if expected["annotated_case_count"] else "pending"
    check(meta["status"] == status, f"{where}: status must be {status!r} (annotated cases decide it)")
    if meta["suite"] == "E9" and meta["synthetic"]["is_synthetic"] is True:
        seed = meta["synthetic"]["seed"]
        for case in cases:
            if "generator_seed" in case["input"]:
                check(
                    case["input"]["generator_seed"] == seed,
                    f"{where}: {case['case_key']} seed != meta seed",
                )


def validate_dataset(directory: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    suite, version = directory.parent.name, directory.name
    where = f"{suite}/{version}"
    meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    cases = load_cases(directory / "cases.jsonl")
    validate_meta(meta, where)
    check(meta["suite"] == suite, f"{where}: meta.suite is {meta['suite']!r}")
    check(meta["version"] == version, f"{where}: meta.version is {meta['version']!r}")
    for index, case in enumerate(cases, start=1):
        validate_case(case, f"{where}:line {index}")
    validate_counts(meta, cases, where)
    keys = [case["case_key"] for case in cases]
    check(len(set(keys)) == len(keys), f"{where}: duplicate case_key")
    return meta, cases


def write_dataset(
    base: Path,
    suite: str,
    version: str,
    meta: dict[str, Any],
    cases: list[dict[str, Any]],
) -> Path:
    directory = base / suite / version
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases)
    (directory / "cases.jsonl").write_text(lines, encoding="utf-8")
    return directory


def base_meta(suite: str = "E1", version: str = "2026-10", **overrides: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "suite": suite,
        "version": version,
        "status": "pending",
        "case_count": 0,
        "annotated_case_count": 0,
        "pending_case_count": 0,
        "positive_count": 0,
        "negative_count": 0,
        "scored_positive_count": 0,
        "scored_negative_count": 0,
        "company_scope": [],
        "source": {
            "kind": "synthetic",
            "description": "unit-test source",
            "retrieved_at": "2026-10-26",
            "items": [{"name": "unit-test", "path": "eval/datasets/README.md"}],
        },
        "license": "CC0-1.0",
        "curator": "unit-test",
        "note": "unit-test fixture",
        "synthetic": {"is_synthetic": False, "how_obtained": "unit-test fixture"},
        "metrics": ["accuracy"],
    }
    meta.update(overrides)
    return meta


# --------------------------------------------------------------------------- AC1


def test_all_suites_present() -> None:
    assert {path.name for path in DATASETS.iterdir() if path.is_dir()} == set(SUITES)
    assert {suite for suite, _, _ in VERSIONS} == set(SUITES)


@pytest.mark.parametrize(("suite", "version", "directory"), VERSIONS, ids=VERSION_IDS)
def test_cases_schema(suite: str, version: str, directory: Path) -> None:
    """AC1: every line in cases.jsonl is a schema-valid case."""
    validate_dataset(directory)


@pytest.mark.parametrize("suite", SUITES)
def test_case_keys_unique(suite: str) -> None:
    """AC1: case_key is unique inside a suite, across all its versions."""
    seen: dict[str, str] = {}
    assert (DATASETS / suite).is_dir(), f"missing suite directory {suite}"
    for version_dir in sorted(path for path in (DATASETS / suite).iterdir() if path.is_dir()):
        for case in load_cases(version_dir / "cases.jsonl"):
            previous = seen.get(case["case_key"])
            assert previous is None, (
                f"{suite}: duplicate case_key {case['case_key']!r} in {previous} and {version_dir.name}"
            )
            seen[case["case_key"]] = version_dir.name


# --------------------------------------------------------------------------- AC2


@pytest.mark.parametrize("suite", ["E1", "E2"])
def test_positive_and_negative_present(suite: str) -> None:
    """AC2: E1/E2 carry both positive and negative samples."""
    meta, cases = load_suite(suite)
    assert meta["positive_count"] > 0
    assert meta["negative_count"] > 0
    assert any(case["negative"] is False for case in cases)
    assert any(case["negative"] is True for case in cases)
    assert meta["positive_count"] == sum(1 for case in cases if not case["negative"])
    assert meta["negative_count"] == sum(1 for case in cases if case["negative"])


@pytest.mark.parametrize(("suite", "version", "directory"), VERSIONS, ids=VERSION_IDS)
def test_case_counts_match_meta(suite: str, version: str, directory: Path) -> None:
    """AC2: case_count and the positive/negative/pending counters match the file."""
    meta, cases = validate_dataset(directory)
    assert meta["case_count"] == len(cases)
    assert meta["annotated_case_count"] + meta["pending_case_count"] == meta["case_count"]
    assert meta["scored_positive_count"] + meta["scored_negative_count"] == meta["annotated_case_count"]


def test_pending_cases_are_explicit_and_not_scored() -> None:
    """AC2: pending cases are marked, have no expected value, and stay out of metrics."""
    e1_meta, e1_cases = load_suite("E1")
    assert e1_meta["status"] == "pending"
    assert e1_meta["annotated_case_count"] == 0
    assert e1_meta["case_count"] == 20
    assert e1_meta["pending_case_count"] == 20
    assert e1_meta["scored_positive_count"] == 0
    assert e1_meta["scored_negative_count"] == 0
    assert all(case.get("pending") is True for case in e1_cases)
    assert all(case["expected"] is None for case in e1_cases)

    e2_meta, e2_cases = load_suite("E2")
    assert e2_meta["status"] == "ready"
    assert e2_meta["case_count"] == 200
    assert e2_meta["annotated_case_count"] == 20
    assert e2_meta["pending_case_count"] == 180
    assert e2_meta["scored_positive_count"] == 10
    assert e2_meta["scored_negative_count"] == 10
    for case in e2_cases:
        if case.get("pending"):
            assert case["expected"] is None
        else:
            assert case["expected"]
            assert case["expected"].get("page")


def test_e1_shells_cover_ten_public_sources() -> None:
    """E1 keeps only 10 public sources and structurally complete shells, never fake labels."""
    meta, cases = load_suite("E1")
    assert meta["planned_company_count"] == 20
    assert len(meta["company_scope"]) == 10
    assert len(meta["source"]["items"]) == 10
    assert meta["synthetic"]["is_synthetic"] is False
    by_company = {key: [] for key in meta["company_scope"]}
    for case in cases:
        by_company[case["input"]["company_key"]].append(case)
    assert all(len(group) == 2 for group in by_company.values())
    assert all({case["negative"] for case in group} == {False, True} for group in by_company.values())
    assert all("shell" in case["tags"] for case in cases)


def test_e2_gold_cases_are_real_extractions() -> None:
    """E2 has exactly 20 annotated gold cases (10 positive / 10 negative) from a public prospectus."""
    _meta, cases = load_suite("E2")
    annotated = [case for case in cases if not case.get("pending")]
    assert len(annotated) == 20
    assert sum(1 for case in annotated if case["negative"]) == 10
    assert sum(1 for case in annotated if not case["negative"]) == 10
    assert len({case["input"]["company_key"] for case in annotated}) == 1
    for case in annotated:
        expected = case["expected"]
        assert isinstance(expected["page"], int)
        assert expected["page"] > 0
        if case["negative"]:
            assert expected["value"] is None
            assert expected["absence_reason"]
        else:
            assert expected["value"] is not None
            assert expected.get("quote") or expected.get("quote_lines")


def test_e4_reuses_e2_and_keeps_split() -> None:
    """E4 is the model-comparison view over E2 and declares its train/eval company split."""
    meta, cases = load_suite("E4")
    assert meta["config"]["base_suite"] == "E2"
    assert len(meta["config"]["models"]) == 3
    assert meta["case_count"] == 20
    assert all(case["input"]["models"] for case in cases)
    assert set(meta["company_scope"]).isdisjoint(meta["config"]["training_company_scope"])


def test_e10_has_ten_page_expectations() -> None:
    """E10 records expected text/tables for 10 pages; the synthetic contract scans stay pending."""
    meta, cases = load_suite("E10")
    annotated = [case for case in cases if not case.get("pending")]
    assert len(annotated) == 10
    assert all(case["expected"]["text_lines"] for case in annotated)
    assert sum(1 for case in annotated if case["expected"]["tables"]) >= 2
    assert sum(1 for case in cases if case.get("pending")) == 2
    assert meta["synthetic"]["is_synthetic"] == "partial"


# --------------------------------------------------------------------------- AC3


def test_company_scope_disjoint() -> None:
    """AC3: entity-resolution (E3) and model-comparison (E4) company scopes never intersect."""
    e3_meta, _ = load_suite("E3")
    e4_meta, _ = load_suite("E4")
    e2_meta, _ = load_suite("E2")
    e3_scope = set(e3_meta["company_scope"])
    e4_scope = set(e4_meta["company_scope"])
    e4_train = set(e4_meta["config"]["training_company_scope"])
    assert e3_scope
    assert e4_scope
    assert e3_scope.isdisjoint(e4_scope)
    assert e3_scope.isdisjoint(e4_train)
    assert e4_scope.isdisjoint(e4_train)
    assert e3_scope.isdisjoint(set(e2_meta["company_scope"]))


# --------------------------------------------------------------------------- AC4


@pytest.mark.parametrize(("suite", "version", "directory"), VERSIONS, ids=VERSION_IDS)
def test_meta_present(suite: str, version: str, directory: Path) -> None:
    """AC4: every suite version explains its sources and whether the data is synthetic."""
    meta, _ = validate_dataset(directory)
    assert meta["source"]["items"], f"{suite}/{version}: no source recorded"
    assert meta["synthetic"]["how_obtained"].strip(), f"{suite}/{version}: no provenance statement"
    assert meta["license"].strip()
    assert meta["curator"].strip()
    assert meta["note"].strip()


@pytest.mark.parametrize(("suite", "version", "directory"), VERSIONS, ids=VERSION_IDS)
def test_no_personal_data(suite: str, version: str, directory: Path) -> None:
    """AC4: no real ID numbers, phone numbers or private-account fields are checked in."""
    text = (directory / "meta.json").read_text(encoding="utf-8") + (directory / "cases.jsonl").read_text(
        encoding="utf-8"
    )
    for pattern, label in ((ID_CARD_PATTERN, "ID-card-like number"), (PHONE_PATTERN, "phone-like number")):
        match = pattern.search(text)
        assert match is None, f"{suite}/{version}: found a {label}"
    for forbidden in FORBIDDEN_VALUES:
        assert forbidden not in text, f"{suite}/{version}: forbidden personal-data marker {forbidden!r}"

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                lowered = key.lower()
                assert not any(marker in lowered for marker in FORBIDDEN_KEYS), (
                    f"{suite}/{version}: forbidden field name {path}.{key}"
                )
                walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]")

    walk(json.loads((directory / "meta.json").read_text(encoding="utf-8")), "meta")
    for case in load_cases(directory / "cases.jsonl"):
        walk(case, "case")


# --------------------------------------------------------------------------- edge cases


def test_empty_dataset_is_allowed_when_pending(tmp_path: Path) -> None:
    """Edge case: a not-yet-annotated dataset passes only as status=pending with case_count=0."""
    meta = base_meta()
    directory = write_dataset(tmp_path, "E1", "2026-10", meta, [])
    validate_dataset(directory)

    ready_meta = deepcopy(meta)
    ready_meta["status"] = "ready"
    ready_meta["version"] = "2026-11"
    ready_dir = write_dataset(tmp_path, "E1", "2026-11", ready_meta, [])
    with pytest.raises(AssertionError, match="status"):
        validate_dataset(ready_dir)

    lying_meta = deepcopy(meta)
    lying_meta["case_count"] = 3
    lying_meta["version"] = "2026-12"
    lying_dir = write_dataset(tmp_path, "E1", "2026-12", lying_meta, [])
    with pytest.raises(AssertionError, match="case_count"):
        validate_dataset(lying_dir)


def test_e9_requires_generator_seed(tmp_path: Path) -> None:
    """Edge case: E9 must record the T35 generator seed, otherwise validation fails."""
    meta, cases = load_suite("E9")
    assert meta["synthetic"]["is_synthetic"] is True
    assert type(meta["synthetic"]["seed"]) is int
    assert meta["synthetic"]["seed"] == 42
    assert all(case["input"]["generator_seed"] == 42 for case in cases)

    broken = deepcopy(meta)
    broken["synthetic"].pop("seed")
    directory = write_dataset(tmp_path, "E9", "2026-10", broken, cases)
    with pytest.raises(AssertionError, match="seed"):
        validate_dataset(directory)


def test_public_source_urls_are_recorded_not_fetched(tmp_path: Path) -> None:
    """Edge case: a dead public URL is recorded as-is; validation never performs network I/O."""
    meta = base_meta(
        source={
            "kind": "public_exchange_filings",
            "description": "dead link kept for provenance",
            "retrieved_at": "2026-10-26",
            "items": [
                {
                    "name": "link that may rot",
                    "url": "https://example.invalid/this-url-does-not-resolve",
                    "note": "recorded only; CI must not fetch it",
                }
            ],
        }
    )
    directory = write_dataset(tmp_path, "E1", "2026-10", meta, [])
    validate_dataset(directory)
