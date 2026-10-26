"""T94 unit tests for the pure helpers behind the real-data acceptance report.

These run offline: no gateway, no Docker, no database.  The live-system part of the task is covered by
``docs/realdata-report.md`` produced by ``scripts/realdata/run_m2m4.py``.
"""

from __future__ import annotations

import io
import subprocess
import sys
import zipfile
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.realdata.report import (  # noqa: E402
    FailureEntry,
    FlowResult,
    StepRecord,
    canonical_manifest_bytes,
    extract_log_evidence,
    fact_stats,
    failure_entries,
    flag_stats,
    format_ratio,
    private_processing_audit,
    render_report,
    rule_coverage,
    summarize,
    validate_failures,
    verify_manifest,
)
from scripts.realdata.run_m2m4 import (  # noqa: E402
    CallResult,
    Config,
    LogCollector,
    dev_token,
    poll_until,
    retry_call,
)

# --------------------------------------------------------------------------- fixtures


def _manifest(files: dict[str, bytes], items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    entries = [
        {"path": path, "sha256": __import__("hashlib").sha256(data).hexdigest(), "bytes": len(data)}
        for path, data in files.items()
    ]
    payload: dict[str, Any] = {
        "generated_at": "2026-10-27T00:00:00Z",
        "template_code": "sac_ipo",
        "template_version": 1,
        "rule_set_versions": {"cn_ipo": "1.1.0"},
        "degraded_level": 0,
        "items": items
        if items is not None
        else [
            {
                "code": "5-12-14-2",
                "title": "关联方清单",
                "status": "generated",
                "reason": None,
                "object_key": "items/5-12-14-2.docx",
                "sha256": None,
                "sort_order": 1,
            }
        ],
        "files": entries,
    }
    return payload


def _zip(
    files: dict[str, bytes], manifest: dict[str, Any], *, extra: dict[str, bytes] | None = None
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in files.items():
            archive.writestr(path, data)
        for path, data in (extra or {}).items():
            archive.writestr(path, data)
        archive.writestr("manifest.json", canonical_manifest_bytes(manifest))
    return buffer.getvalue()


def _step(flow_id: str, index: int, *, ok: bool, title: str = "步骤") -> StepRecord:
    return StepRecord(
        flow_id=flow_id,
        index=index,
        title=title,
        request="GET /x",
        http_status=200 if ok else 501,
        error_code=None if ok else "NOT_IMPLEMENTED",
        expected="200",
        actual="200 ok" if ok else "NOT_IMPLEMENTED（not implemented）",
        ok=ok,
        root_cause="" if ok else "services/gateway/src/nexus_gateway/routers/issuers.py:24-44",
        log_hint=("issuers/search",),
    )


def _flows() -> list[FlowResult]:
    flows = [
        FlowResult(id="1", title="北交所项目"),
        FlowResult(id="2", title="港股项目"),
        FlowResult(id="3", title="私有资料上传与抽取"),
        FlowResult(id="4", title="底稿导出（sac_ipo）"),
    ]
    flows[0].add(_step("1", 1, ok=False, title="搜索 bse 发行人"))
    flows[0].add(
        StepRecord(flow_id="1", index=2, title="建项目", blocked=True, expected="201", actual="未执行")
    )
    flows[1].add(_step("2", 1, ok=False, title="搜索 hkex 发行人"))
    flows[2].add(_step("3", 1, ok=True, title="上传 bank_statement"))
    flows[3].add(_step("4", 1, ok=False, title="获取 sac_ipo 模板"))
    return flows


# --------------------------------------------------------------------------- AC1: four flows recorded


def test_report_renders_all_four_flows_even_when_they_fail() -> None:
    report = render_report(flows=_flows(), failures=[], meta={"base_url": "http://127.0.0.1:8000/api/v1"})
    for heading in (
        "## 流程 1：北交所项目",
        "## 流程 2：港股项目",
        "## 流程 3：私有资料上传与抽取",
        "## 流程 4：底稿导出（sac_ipo）",
    ):
        assert heading in report
    # Blocked steps stay visible in the flow table instead of being dropped.
    assert "未执行" in report
    assert "## 失败清单" in report


def test_report_renders_environment_notes_as_a_section() -> None:
    report = render_report(
        flows=[],
        failures=[],
        meta={"base_url": "x", "environment_note": ["OPA: 500 INTERNAL_ERROR", "vault: 502"]},
    )
    assert "## 运行环境与已绕过的问题" in report
    assert "- OPA: 500 INTERNAL_ERROR" in report
    assert "- vault: 502" in report
    assert "| environment_note |" not in report


def test_summary_counts_passed_failed_blocked_steps() -> None:
    summary = summarize(_flows())
    assert summary.flows == 4
    assert summary.flows_ok == 1  # flow 3's only recorded step passed
    assert summary.flows_failed == 3
    assert summary.passed == 1
    assert summary.failed == 3
    assert summary.blocked == 1
    assert summary.steps == 5


def test_flow_status_is_blocked_when_only_blocked_steps_fail() -> None:
    flow = FlowResult(id="4", title="导出")
    flow.add(StepRecord(flow_id="4", index=1, title="前置条件", blocked=True))
    assert flow.status_label == "阻塞"
    assert flow.ok is False


# --------------------------------------------------------------------------- AC2: failure list fields


def test_failure_entries_carry_http_logs_and_root_cause() -> None:
    calls: list[tuple[str, ...]] = []

    def fake_logs(keywords: Sequence[str]) -> list[str]:
        calls.append(tuple(keywords))
        return ["[gateway] GET /api/v1/issuers/search?exchange=bse 501"]

    entries = failure_entries(_flows(), log_provider=fake_logs)
    assert [entry.id for entry in entries] == ["F1", "F2", "F3"]
    assert all("501 NOT_IMPLEMENTED" == entry.http for entry in entries)
    assert all(entry.logs for entry in entries)
    assert all(entry.root_cause for entry in entries)
    assert calls
    assert "issuers/search" in calls[0]
    assert validate_failures(entries) == []


def test_report_failure_list_has_the_four_required_sections() -> None:
    entries = failure_entries(_flows(), log_provider=lambda keywords: ["[gateway] GET /issuers/search 501"])
    report = render_report(flows=_flows(), failures=entries, meta={})
    assert "### F1 1-1 搜索 bse 发行人" in report
    for field in ("**现象**", "**HTTP 状态与错误码**", "**相关日志**", "**根因所在文件**"):
        assert field in report


def test_validate_failures_reports_missing_sections() -> None:
    incomplete = FailureEntry(id="F9", flow_id="1", flow_title="北交所项目", title="x", symptom="", http="—")
    problems = validate_failures([incomplete])
    assert len(problems) == 1
    assert "symptom" in problems[0]
    assert "http" in problems[0]
    assert "logs" in problems[0]
    assert "root_cause" in problems[0]


def test_extract_log_evidence_filters_and_limits() -> None:
    source = "\n".join(
        [
            "INFO GET /api/v1/projects 200",
            "WARNING LOCAL_MODEL_UNAVAILABLE: vllm down",
            "INFO bank import failed: local_model_unavailable",
            "INFO unrelated",
        ]
    )
    kept = extract_log_evidence(source, ["local_model_unavailable"], limit=5)
    assert kept == [
        "WARNING LOCAL_MODEL_UNAVAILABLE: vllm down",
        "INFO bank import failed: local_model_unavailable",
    ]
    assert extract_log_evidence(source, [], limit=5) == []


# --------------------------------------------------------------------------- AC3: manifest verification


def test_verify_manifest_accepts_an_intact_package() -> None:
    files = {"items/5-12-14-2.docx": b"working paper", "items/3-8-1.xlsx": b"bank rows"}
    manifest = _manifest(files)
    check = verify_manifest(_zip(files, manifest), manifest)
    assert check.ok, check.problems
    assert check.files_checked == 2
    assert check.items_checked == 1
    assert check.tampered == []
    assert check.missing == []
    assert check.extra == []


def test_verify_manifest_reports_the_tampered_file_by_path() -> None:
    files = {"items/5-12-14-2.docx": b"working paper", "items/3-8-1.xlsx": b"bank rows"}
    manifest = _manifest(files)
    tampered = dict(files)
    tampered["items/3-8-1.xlsx"] = b"tampered content"
    check = verify_manifest(_zip(tampered, manifest), manifest)
    assert check.ok is False
    assert check.tampered == ["items/3-8-1.xlsx"]
    assert "tampered:items/3-8-1.xlsx" in check.problems
    assert "items/5-12-14-2.docx" not in check.problems


def test_verify_manifest_reports_missing_and_extra_members() -> None:
    files = {"items/5-12-14-2.docx": b"working paper"}
    manifest = _manifest(files)
    check = verify_manifest(_zip({}, manifest), manifest)
    assert check.ok is False
    assert check.missing == ["items/5-12-14-2.docx"]
    assert "missing:items/5-12-14-2.docx" in check.problems

    payload = _zip(files, manifest, extra={"items/secret.docx": b"unlisted"})
    check = verify_manifest(payload, manifest)
    assert check.extra == ["items/secret.docx"]
    assert "extra:items/secret.docx" in check.problems


def test_verify_manifest_rejects_invalid_zip() -> None:
    check = verify_manifest(b"%PDF-not-a-zip", _manifest({}))
    assert check.ok is False
    assert check.problems == ["zip: BadZipFile"]


def test_verify_manifest_checks_catalogue_numbering_and_reasons() -> None:
    files = {"items/a.docx": b"a"}
    items = [
        {"code": "5-12-14-2", "status": "generated", "sort_order": 2},
        {"code": "5-12-14-2", "status": "manual_required", "sort_order": 1, "reason": None},
        {"code": "", "status": "not_applicable", "sort_order": 3},
    ]
    check = verify_manifest(_zip(files, _manifest(files, items)), _manifest(files, items))
    assert check.ok is False
    assert any("编号重复" in problem for problem in check.problems)
    assert any("缺少 reason" in problem for problem in check.problems)
    assert any("未递增" in problem for problem in check.problems)
    assert any("缺少目录编号" in problem for problem in check.problems)


def test_verify_manifest_detects_manifest_self_hash_mismatch() -> None:
    files = {"items/a.docx": b"a"}
    manifest = _manifest(files)
    manifest["manifest_sha256"] = "0" * 64
    check = verify_manifest(_zip(files, manifest), manifest)
    assert check.ok is False
    assert any("manifest_sha256 不匹配" in problem for problem in check.problems)


# --------------------------------------------------------------------------- statistics


def test_fact_stats_reports_verified_ratio_as_decimal() -> None:
    stats = fact_stats(
        [
            {"verify_status": "verified"},
            {"verify_status": "verified_fuzzy"},
            {"verify_status": "unverified"},
        ]
    )
    assert stats["total"] == 3
    assert stats["verified"] == 1
    assert stats["verified_fuzzy"] == 1
    assert stats["unverified"] == 1
    assert stats["verified_ratio"] == Decimal("0.6667")
    assert format_ratio(stats["verified_ratio"]) == "66.67%"
    assert format_ratio(None) == "—"


def test_flag_stats_groups_by_rule_and_status() -> None:
    stats = flag_stats(
        [
            {"rule_id": "CN-01", "outcome": "hit", "review_status": "open"},
            {"rule_id": "CN-01", "outcome": "hit", "review_status": "confirmed"},
            {"rule_id": "CN-02", "outcome": "data_insufficient", "review_status": "open"},
        ]
    )
    assert list(stats) == ["CN-01", "CN-02"]
    assert stats["CN-01"] == {
        "total": 2,
        "hit": 2,
        "data_insufficient": 0,
        "open": 1,
        "confirmed": 1,
        "dismissed": 0,
    }
    assert stats["CN-02"]["data_insufficient"] == 1


def test_rule_coverage_is_keyed_and_sorted() -> None:
    coverage = rule_coverage(
        {
            "coverage": [
                {"rule_id": "HK-02", "title": "b", "targets": 3, "targets_with_data": 1, "hits": 0},
                {"rule_id": "HK-01", "title": "a", "targets": 2, "targets_with_data": 2, "hits": 1},
            ]
        }
    )
    assert list(coverage) == ["HK-01", "HK-02"]
    assert coverage["HK-01"]["hits"] == 1
    assert coverage["HK-01"]["targets_with_data"] == 2


# --------------------------------------------------------------------------- edge cases


def test_retry_call_recovers_on_the_second_attempt() -> None:
    statuses = [429, 200]
    calls: list[int] = []

    def call() -> CallResult:
        status = statuses.pop(0)
        calls.append(status)
        return CallResult(method="GET", path="/issuers/search", status_code=status)

    result = retry_call(call, attempts=3, sleeper=lambda _: None)
    assert result.status_code == 200
    assert result.attempts == 2
    assert len(calls) == 2


def test_retry_call_marks_persistent_rate_limit_as_external_after_three_attempts() -> None:
    calls: list[int] = []

    def call() -> CallResult:
        calls.append(1)
        return CallResult(method="GET", path="/issuers/search", status_code=503)

    result = retry_call(call, attempts=3, sleeper=lambda _: None)
    assert len(calls) == 3
    assert result.attempts == 3
    assert result.external is True


def test_retry_call_does_not_retry_contract_errors() -> None:
    calls: list[int] = []

    def call() -> CallResult:
        calls.append(1)
        return CallResult(method="GET", path="/issuers/search", status_code=501, error_code="NOT_IMPLEMENTED")

    result = retry_call(call, attempts=3, sleeper=lambda _: None)
    assert len(calls) == 1
    assert result.attempts == 1
    assert result.external is False


def test_retry_call_retries_transport_errors() -> None:
    calls: list[int] = []

    def call() -> CallResult:
        calls.append(1)
        if len(calls) < 2:
            return CallResult(method="GET", path="/x", transport_error="ReadTimeout")
        return CallResult(method="GET", path="/x", status_code=200)

    result = retry_call(call, attempts=3, sleeper=lambda _: None)
    assert len(calls) == 2
    assert result.status_code == 200


def test_poll_until_stops_when_predicate_matches() -> None:
    values = iter(["ingesting", "parsing", "reviewing"])
    slept: list[float] = []
    value, attempts, completed = poll_until(
        lambda: next(values),
        lambda status: status in {"reviewing", "partial", "failed"},
        timeout_s=60,
        interval_s=5,
        clock=lambda: 0.0,
        sleeper=slept.append,
    )
    assert (value, attempts, completed) == ("reviewing", 3, True)
    assert slept == [5, 5]


def test_poll_until_times_out() -> None:
    now = [0.0]
    slept: list[float] = []

    def clock() -> float:
        return now[0]

    def sleeper(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    value, attempts, completed = poll_until(
        lambda: {"status": "parsing"},
        lambda body: body["status"] == "reviewing",
        timeout_s=10,
        interval_s=5,
        clock=clock,
        sleeper=sleeper,
    )
    assert value == {"status": "parsing"}
    assert completed is False
    assert attempts >= 3
    assert sum(slept) >= 10


def test_private_cloud_route_is_always_a_violation() -> None:
    violations = private_processing_audit(
        [{"doc_type": "contract", "route": "cloud", "succeeded": True}],
        local_model_available=True,
    )
    assert violations
    assert "云端模型" in violations[0]


def test_private_success_without_local_model_is_a_violation() -> None:
    violations = private_processing_audit(
        [{"doc_type": "visit_record", "route": "unknown", "succeeded": True}],
        local_model_available=False,
    )
    assert violations
    assert "无法证明未走云端" in violations[0]


def test_private_local_model_unavailable_is_not_a_violation() -> None:
    observations = [
        {
            "doc_type": "contract",
            "route": "local",
            "succeeded": False,
            "error_code": "local_model_unavailable",
        },
        {"doc_type": "bank_statement", "route": "failed", "succeeded": False},
    ]
    assert private_processing_audit(observations, local_model_available=False) == []
    # With vLLM up, a successful extraction through the local route is expected and fine.
    assert (
        private_processing_audit(
            [{"doc_type": "contract", "route": "local", "succeeded": True}], local_model_available=True
        )
        == []
    )


def test_dev_token_prefers_the_last_token_line() -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="warning: venv mismatch\neyJhbGciOi.fake.token\n\n",
            stderr="",
        )

    token = dev_token("demo-broker", "analyst", "demo-ipo", "demo-analyst", runner=fake_run)
    assert token == "eyJhbGciOi.fake.token"
    assert calls[0][3:6] == ["ORG=demo-broker", "ROLES=analyst", "GROUPS=demo-ipo"]


def test_log_collector_prefixes_service_and_caches_reads(tmp_path: Path) -> None:
    reads: list[str] = []

    def reader(service: str, since: str) -> str:
        reads.append(service)
        return f"{service}: LOCAL_MODEL_UNAVAILABLE" if service == "vault-worker" else "unrelated"

    collector = LogCollector(services=("gateway", "vault-worker"), reader=reader, limit=4)
    evidence = collector.evidence(["local_model_unavailable"])
    assert evidence == ["[vault-worker] vault-worker: LOCAL_MODEL_UNAVAILABLE"]
    collector.evidence(["unrelated"])
    assert reads.count("gateway") == 1
    assert reads.count("vault-worker") == 1


def test_log_collector_compacts_json_log_lines() -> None:
    raw = (
        '{"text": "WARNING vault: LOCAL_MODEL_UNAVAILABLE vllm down\\n", "record": '
        '{"message": "LOCAL_MODEL_UNAVAILABLE", "level": {"name": "WARNING"}}}'
    )
    collector = LogCollector(services=("vault-worker",), reader=lambda service, since: raw, limit=4)
    assert collector.evidence(["local_model_unavailable"]) == [
        "[vault-worker] WARNING vault: LOCAL_MODEL_UNAVAILABLE vllm down"
    ]


def test_config_defaults_match_the_documented_local_stack() -> None:
    config = Config()
    assert config.base_url == "http://127.0.0.1:8000/api/v1"
    assert config.org == "demo-broker"
    assert config.group == "demo-ipo"
    assert config.flows == ("1", "2", "3", "4")
    assert config.poll_timeout_s == 90 * 60
