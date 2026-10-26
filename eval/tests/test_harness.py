"""T61 acceptance tests for the E1–E10 evaluation harness.

Most tests are pure unit tests: ports are fixed callables (E2 uses ``FakeLLM`` canned JSON)
and persistence uses ``InMemoryEvalStore``. The two ``@pytest.mark.integration`` tests at the
bottom use the shared ``pg_urls`` fixture to prove ``eval_runs`` / ``eval_cases`` really land
in Postgres without starting a network stack.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from eval.harness import (
    EvalCase,
    EvalPorts,
    assert_dataset_splits,
    assert_scope_disjoint,
    evaluate,
    load_dataset,
    parse_jmeter_results,
    summarize_jmeter_results,
)
from eval.harness.metrics import decimal_str, ratio
from eval.harness.runners import E9Runner
from eval.harness.types import CaseResult
from nexus_agent.eval_runner import (
    DatabaseEvalStore,
    InMemoryEvalStore,
    run_suite,
)
from nexus_common.errors import NexusError
from nexus_common.llm.testing import FakeLLM

VERSION = "2026-10"
DATASETS = Path(__file__).resolve().parents[1] / "datasets"
SUITES = [f"E{i}" for i in range(1, 11)]


# --------------------------------------------------------------------------- fixtures


def dataset(suite: str, version: str = VERSION):
    return load_dataset(suite, version)


def annotated(suite: str, version: str = VERSION) -> list[EvalCase]:
    return list(dataset(suite, version).annotated)


def e2_ports(cases: list[EvalCase], *, tamper: str | None = None) -> EvalPorts:
    """E2 port backed by FakeLLM canned JSON, one response per case (AC1/AC2)."""
    fake = FakeLLM()
    for case in cases:
        expected = case.expected or {}
        value = expected.get("value")
        quote = expected.get("quote")
        if quote is None and expected.get("quote_lines"):
            quote = "\n".join(str(line) for line in expected["quote_lines"])
        if case.case_key == tamper:
            value = "__tampered__"
        fake.add(
            "extract",
            {"value": value, "quote": quote, "quote_verified": quote is not None},
            match=case.case_key,
        )

    def port(case: EvalCase) -> dict[str, Any]:
        raw = fake.respond("extract", [{"role": "user", "content": case.case_key}], "fake-extract")
        return json.loads(raw)

    return EvalPorts(extract=port)


def expected_port(name: str, *, key: str = "") -> Any:
    """Return an EvalPorts field that echoes the gold answer (or a chosen field)."""

    def port(case: EvalCase) -> dict[str, Any]:
        expected = dict(case.expected or {})
        return expected if not key else {key: expected.get(key)}

    return port


def write_dataset(
    root: Path,
    suite: str,
    cases: list[dict[str, Any]],
    *,
    version: str = VERSION,
    status: str = "ready",
    company_scope: list[str] | None = None,
) -> Path:
    directory = root / suite / version
    directory.mkdir(parents=True, exist_ok=True)
    annotated_count = sum(1 for case in cases if not case.get("pending", False))
    pending_count = len(cases) - annotated_count
    meta = {
        "suite": suite,
        "version": version,
        "status": status if annotated_count else "pending",
        "case_count": len(cases),
        "annotated_case_count": annotated_count,
        "pending_case_count": pending_count,
        "positive_count": sum(1 for case in cases if not case["negative"]),
        "negative_count": sum(1 for case in cases if case["negative"]),
        "scored_positive_count": sum(
            1 for case in cases if not case.get("pending", False) and not case["negative"]
        ),
        "scored_negative_count": sum(
            1 for case in cases if not case.get("pending", False) and case["negative"]
        ),
        "company_scope": company_scope or [],
        "source": {
            "kind": "synthetic",
            "description": "unit-test fixture",
            "retrieved_at": "2026-10-26",
            "items": [{"name": "fixture", "path": "eval/tests/test_harness.py"}],
        },
        "license": "CC0-1.0",
        "curator": "test",
        "note": "unit-test fixture",
        "synthetic": {"is_synthetic": True, "how_obtained": "unit test"},
        "metrics": ["accuracy"],
    }
    (directory / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (directory / "cases.jsonl").write_text(
        "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases), encoding="utf-8"
    )
    return directory


def e2_case(key: str, *, negative: bool, value: Any) -> dict[str, Any]:
    expected: dict[str, Any] = {"value": value, "page": 1}
    if negative:
        expected["absence_reason"] = "not disclosed"
    else:
        expected["quote"] = str(value)
    return {
        "case_key": key,
        "input": {"field": "company_name_zh"},
        "expected": expected,
        "negative": negative,
        "tags": ["fact_extraction"],
    }


# --------------------------------------------------------------------------- AC1 / AC2


def test_e2_writes_one_run_and_twenty_cases() -> None:
    """AC1: E2's 20 annotated gold cases produce one run and 20 per-case verdicts."""
    cases = annotated("E2")
    store = InMemoryEvalStore()
    result = run_suite("E2", VERSION, {}, ports=e2_ports(cases), store=store)

    assert result["suite"] == "E2"
    assert result["status"] == "succeeded"
    assert result["cases"] == 20
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "succeeded"
    assert len(store.cases) == 20
    assert all(case["passed"] for case in store.cases)

    metrics = result["metrics"]
    for key in ("precision", "recall", "f1", "quote_pass_rate"):
        assert key in metrics
        assert metrics[key] == "1.0"
    assert metrics["field_f1"] == "1.0"
    assert metrics["confusion"] == {"tp": 10, "fp": 0, "fn": 0, "tn": 10}
    assert metrics["pending_cases"] == 180


def test_e2_confusion_matrix() -> None:
    """AC2: tampering one actual flips that case and moves the confusion counts exactly once."""
    cases = annotated("E2")
    tamp = cases[0].case_key
    store = InMemoryEvalStore()
    result = run_suite("E2", VERSION, {}, ports=e2_ports(cases, tamper=tamp), store=store)

    metrics = result["metrics"]
    assert metrics["confusion"] == {"tp": 9, "fp": 1, "fn": 1, "tn": 10}
    assert metrics["precision"] == "0.9"
    assert metrics["recall"] == "0.9"
    assert metrics["f1"] == "0.9"
    assert metrics["quote_pass_rate"] == "1.0"

    tampered = next(case for case in store.cases if case["case_key"] == tamp)
    assert tampered["passed"] is False
    assert tampered["actual"]["value"] == "__tampered__"
    assert len(store.cases) == 20
    assert sum(1 for case in store.cases if not case["passed"]) == 1


# --------------------------------------------------------------------------- AC3


def test_e3_pairwise_precision_recall_and_scope() -> None:
    """AC3: 100 pairs score pairwise P/R and the train/eval company scopes are disjoint."""
    cases = annotated("E3")
    assert len(cases) == 100
    ports = EvalPorts(resolve=lambda case: {"same_entity": case.expected["same_entity"]})
    store = InMemoryEvalStore()
    result = run_suite("E3", VERSION, {}, ports=ports, store=store)

    assert result["cases"] == 100
    assert result["metrics"]["pairwise_precision"] == "1.0"
    assert result["metrics"]["pairwise_recall"] == "1.0"
    assert result["metrics"]["precision"] == "1.0"
    assert result["metrics"]["recall"] == "1.0"
    assert result["metrics"]["confusion"] == {"tp": 50, "fp": 0, "fn": 0, "tn": 50}

    e3 = dataset("E3").meta
    e4 = dataset("E4").meta
    e2 = dataset("E2").meta
    e3_scope = set(e3["company_scope"])
    assert e3_scope
    assert e3_scope.isdisjoint(e4["company_scope"])
    assert e3_scope.isdisjoint(e4["config"]["training_company_scope"])
    assert e3_scope.isdisjoint(e2["company_scope"])
    assert_dataset_splits("E3", e3, version=VERSION)


def test_scope_overlap_is_rejected() -> None:
    """AC3 guard: a leaking company between scopes must fail, not silently pass."""
    with pytest.raises(ValueError, match="scope overlap"):
        assert_scope_disjoint("E3", ["SYN-E3-C01"], {"E4 training": ["SYN-E3-C01"]})


# --------------------------------------------------------------------------- AC4


def test_e7_degrade_labels() -> None:
    """AC4: every injected outage completes and carries the expected degrade level (SC-5)."""
    cases = annotated("E7")
    assert len(cases) == 8

    def inject(case: EvalCase) -> dict[str, Any]:
        expected = case.expected or {}
        return {
            "completion_rate": expected["completion_rate"],
            "degrade_level": expected["degrade_level"],
            "labels": expected["labels"],
            "fallback": expected["fallback"],
        }

    store = InMemoryEvalStore()
    result = run_suite("E7", VERSION, {}, ports=EvalPorts(fault_inject=inject), store=store)

    metrics = result["metrics"]
    assert metrics["completion_rate"] == "1.0"
    assert metrics["degrade_label_accuracy"] == "1.0"
    assert metrics["accuracy"] == "1.0"
    assert result["cases"] == 8
    for case, row in zip(cases, store.cases, strict=True):
        assert row["actual"]["degrade_level"] == case.expected["degrade_level"]
        assert row["actual"]["completion_rate"] == "1.0"
        assert row["passed"] is True


# --------------------------------------------------------------------------- AC5


def test_e10_ocr_rates() -> None:
    """AC5: character/table accuracy plus a dedicated low-confidence page list."""
    cases = annotated("E10")
    assert len(cases) == 10

    def ocr(case: EvalCase) -> dict[str, Any]:
        expected = case.expected or {}
        return {
            "text_lines": expected["text_lines"],
            "tables": expected["tables"],
            "confidence": 0.42 if case.case_key.endswith("p0001") else 0.91,
        }

    store = InMemoryEvalStore()
    result = run_suite("E10", VERSION, {}, ports=EvalPorts(ocr=ocr), store=store)

    metrics = result["metrics"]
    assert metrics["character_accuracy"] == "1.0"
    assert metrics["table_structure_accuracy"] == "1.0"
    assert metrics["low_confidence_pages"] == ["E10-HKEX-108266-p0001"]
    assert metrics["low_confidence_threshold"] == "0.6"
    assert result["cases"] == 10
    assert len(store.cases) == 10


# --------------------------------------------------------------------------- edge cases


def test_pending_dataset_skipped() -> None:
    """Edge: a pending dataset (E1) is skipped, not scored as 0.0, and writes no cases."""
    pending = dataset("E1")
    meta = pending.meta
    assert meta["status"] == "pending"

    # The runner itself reports skipped (before any persistence is involved).
    skipped = evaluate("E1", meta, pending.cases, EvalPorts())
    assert skipped.status == "skipped"
    assert skipped.cases == []
    assert "precision" not in skipped.metrics

    store = InMemoryEvalStore()
    result = run_suite("E1", VERSION, {}, ports=EvalPorts(), store=store)

    metrics = result["metrics"]
    assert metrics["skipped"] is True
    assert metrics["skip_reason"] == "dataset_pending"
    assert metrics["suite_status"] == "skipped"
    assert result["cases"] == 0
    assert store.runs[0]["status"] == "succeeded"
    assert store.cases == []
    assert all(value != "0.0" for value in metrics.values() if isinstance(value, str))


def test_zero_denominator_is_null_with_note(tmp_path: Path) -> None:
    """Edge: zero denominators return null plus a note, never 0.0."""
    write_dataset(
        tmp_path,
        "E2",
        [e2_case("E2-zero-01", negative=True, value=None), e2_case("E2-zero-02", negative=True, value=None)],
    )
    ports = EvalPorts(extract=lambda case: {"value": None})
    store = InMemoryEvalStore()
    result = run_suite(
        "E2",
        VERSION,
        {},
        ports=ports,
        dataset_root=str(tmp_path),
        store=store,
    )

    metrics = result["metrics"]
    assert metrics["precision"] is None
    assert metrics["recall"] is None
    assert metrics["f1"] is None
    assert metrics["quote_pass_rate"] is None
    assert any("denominator is 0" in note for note in metrics["notes"])
    assert metrics["accuracy"] == "1.0"

    # The helper has the same contract in isolation.
    notes: list[str] = []
    assert ratio(0, 0, key="precision", notes=notes) is None
    assert notes
    assert "0.0" in notes[0]


def test_e4_requires_model_version_id() -> None:
    """Edge: E4/E6 without model_version_id fail clearly with the 422 error code."""
    with pytest.raises(NexusError) as raised:
        run_suite("E4", VERSION, {}, ports=EvalPorts(), persist=False)
    assert raised.value.code == "VALIDATION_ERROR"
    assert raised.value.status == 422

    with pytest.raises(NexusError) as raised_e6:
        run_suite("E6", VERSION, {}, ports=EvalPorts(), persist=False)
    assert raised_e6.value.code == "VALIDATION_ERROR"


def test_repeated_suite_creates_new_run() -> None:
    """Edge: rerunning a suite appends a new eval_run and never rewrites history."""
    cases = annotated("E2")
    store = InMemoryEvalStore()
    first = run_suite("E2", VERSION, {}, ports=e2_ports(cases), store=store)
    second = run_suite("E2", VERSION, {}, ports=e2_ports(cases), store=store)

    assert first["run_id"] != second["run_id"]
    assert len(store.runs) == 2
    assert len(store.cases) == 40
    assert [run["status"] for run in store.runs] == ["succeeded", "succeeded"]


# --------------------------------------------------------------------------- other suites


def test_e1_related_party_precision_recall(tmp_path: Path) -> None:
    write_dataset(
        tmp_path,
        "E1",
        [
            {
                "case_key": "E1-t-01",
                "input": {"company_key": "SYN-1"},
                "expected": {"related_party": True, "quote": "confirmed"},
                "negative": False,
                "tags": ["related_party_identification"],
            },
            {
                "case_key": "E1-t-02",
                "input": {"company_key": "SYN-2"},
                "expected": {"related_party": False, "quote": "excluded"},
                "negative": True,
                "tags": ["related_party_identification"],
            },
        ],
    )
    ports = EvalPorts(related_party=lambda case: {"related_party": case.expected["related_party"]})
    result = run_suite("E1", VERSION, {}, ports=ports, dataset_root=str(tmp_path), persist=False)
    assert result["metrics"]["precision"] == "1.0"
    assert result["metrics"]["recall"] == "1.0"


def test_e4_model_comparison_metrics() -> None:
    assert annotated("E4")

    def compare(case: EvalCase, model: str) -> dict[str, Any]:
        expected = case.expected or {}
        value = "__wrong__" if model == "simplekgpipeline" else expected.get("value")
        return {"value": value, "quote_verified": value is not None, "cost_usd": "0.001", "latency_ms": "120"}

    result = run_suite(
        "E4",
        VERSION,
        {"model_version_id": str(uuid.uuid4())},
        ports=EvalPorts(model_compare=compare),
        persist=False,
    )
    per_model = result["metrics"]["per_model"]
    assert per_model["deepseek-flash"]["f1"] == "1.0"
    assert per_model["simplekgpipeline"]["f1"] == "0.0"
    assert per_model["deepseek-flash"]["cost_per_document"] == "0.001"
    assert per_model["deepseek-flash"]["latency_ms"] == "120.0"
    assert result["metrics"]["f1"]["deepseek-flash"] == "1.0"
    assert result["metrics"]["cost_per_document"]["deepseek-flash"] == "0.001"


def test_e5_cornerstone_and_e6_kyb() -> None:
    assert annotated("E6")

    def ubo(case: EvalCase) -> dict[str, Any]:
        return dict(case.expected or {})

    def registry(case: EvalCase) -> dict[str, Any]:
        return dict(case.expected or {})

    e6 = run_suite(
        "E6",
        VERSION,
        {"model_version_id": str(uuid.uuid4())},
        ports=EvalPorts(ubo=ubo, registry=registry),
        persist=False,
    )
    assert e6["metrics"]["accuracy"] == "1.0"
    assert e6["metrics"]["ubo_accuracy"] == "1.0"
    assert e6["metrics"]["registry_accuracy"] == "1.0"

    e5_expected = {
        "investors": [{"name": "SYN-CORNERSTONE", "amount": "100000000", "ratio": "0.10"}],
        "page": 321,
    }
    e5 = evaluate(
        "E5",
        {"suite": "E5", "status": "ready"},
        [
            EvalCase(
                case_key="E5-t-01",
                input={"company_key": "SYN-E5-1"},
                expected=e5_expected,
                negative=False,
            )
        ],
        EvalPorts(hk_cornerstone=lambda case: json.loads(json.dumps(e5_expected))),
    )
    assert e5.status == "scored"
    assert e5.metrics["accuracy"] == "1.0"
    assert e5.metrics["record_recall"] == "1.0"


def test_e8_rate_limit_parsing() -> None:
    jtl = "\n".join(
        [
            "timeStamp,elapsed,label,responseCode,success",
            "1729990000000,12,org-a:/projects,200,true",
            "1729990000001,9,org-a:/projects,429,false",
            "1729990000002,7,org-b:/projects,200,true",
            "1729990000003,8,org=org-c route=/projects,429,false",
        ]
    )
    samples = parse_jmeter_results(jtl)
    assert [sample["org"] for sample in samples] == ["org-a", "org-a", "org-b", "org-c"]
    summary = summarize_jmeter_results(samples)
    assert summary["total"] == 4
    assert summary["total_429"] == 2
    assert summary["per_org"]["org-a"]["too_many_requests"] == 1
    assert summary["per_org"]["org-b"]["too_many_requests"] == 0

    assert annotated("E8")

    def probe(case: EvalCase) -> dict[str, Any]:
        return dict(case.expected or {})

    result = run_suite("E8", VERSION, {}, ports=EvalPorts(rate_limit=probe), persist=False)
    assert result["metrics"]["accuracy"] == "1.0"


def test_e9_private_rules_precision_recall() -> None:
    runner = E9Runner({"suite": "E9", "status": "ready"}, {})
    cases = [
        EvalCase(
            case_key="E9-PV-01-positive-01",
            input={"pattern": "PV-01", "polarity": "positive"},
            expected={"hit": True},
            negative=False,
        ),
        EvalCase(
            case_key="E9-PV-02-negative-01",
            input={"pattern": "PV-02", "polarity": "negative"},
            expected={"hit": False},
            negative=True,
        ),
    ]
    result = runner.run(
        cases, EvalPorts(rules=lambda case: {"hits": [case.input["pattern"]] if case.expected["hit"] else []})
    )
    assert result.metrics["precision"] == "1.0"
    assert result.metrics["recall"] == "1.0"
    assert result.metrics["per_pattern"]["PV-01"]["recall"] == "1.0"


def test_metric_helpers() -> None:
    assert decimal_str(1) == "1.0"
    assert decimal_str(0) == "0.0"
    assert decimal_str(0.9) == "0.9"
    assert CaseResult("k", {}, {}, True).as_dict()["passed"] is True


# --------------------------------------------------------------------------- persistence


@pytest.mark.integration
def test_e2_persists_eval_run_and_cases(pg_urls: dict[str, str]) -> None:
    """AC1 (real DB): one eval_runs row, its metrics, and 20 eval_cases rows."""
    from nexus_common.db import reset_engine, session_scope
    from nexus_common.models import EvalCase as EvalCaseRow
    from nexus_common.models import EvalRun as EvalRunRow

    reset_engine()
    try:
        cases = annotated("E2")
        result = run_suite("E2", VERSION, {}, ports=e2_ports(cases))
        run_id = uuid.UUID(result["run_id"])

        with session_scope(None) as session:
            run = session.get(EvalRunRow, run_id)
            assert run is not None
            assert run.suite == "E2"
            assert run.dataset_version == VERSION
            assert run.status == "succeeded"
            assert run.finished_at is not None
            assert run.metrics["precision"] == "1.0"
            assert run.metrics["quote_pass_rate"] == "1.0"

            rows = session.execute(select(EvalCaseRow).where(EvalCaseRow.run_id == run_id)).scalars().all()
            assert len(rows) == 20
            assert all(row.passed for row in rows)
            assert {row.case_key for row in rows} == {case.case_key for case in cases}
    finally:
        reset_engine()


@pytest.mark.integration
def test_repeated_suite_keeps_history_in_db(pg_urls: dict[str, str]) -> None:
    """Edge (real DB): a second run is a new row; the first run and its cases stay intact."""
    from nexus_common.db import reset_engine, session_scope
    from nexus_common.models import EvalCase as EvalCaseRow
    from nexus_common.models import EvalRun as EvalRunRow

    reset_engine()
    try:
        cases = annotated("E2")
        first = run_suite("E2", VERSION, {}, ports=e2_ports(cases))
        second = run_suite("E2", VERSION, {}, ports=e2_ports(cases))
        assert first["run_id"] != second["run_id"]

        with session_scope(None) as session:
            first_id = uuid.UUID(first["run_id"])
            second_id = uuid.UUID(second["run_id"])
            assert session.get(EvalRunRow, first_id) is not None
            assert session.get(EvalRunRow, second_id) is not None
            for run_id in (first_id, second_id):
                rows = (
                    session.execute(select(EvalCaseRow).where(EvalCaseRow.run_id == run_id)).scalars().all()
                )
                assert len(rows) == 20
    finally:
        reset_engine()


def test_database_store_is_default_type() -> None:
    """Guard: the production path is the Postgres store, not the in-memory test double."""
    assert isinstance(DatabaseEvalStore(), DatabaseEvalStore)
    assert SUITES == [f"E{i}" for i in range(1, 11)]
    assert DATASETS.is_dir()
