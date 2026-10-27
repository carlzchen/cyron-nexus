"""Pure helpers behind the T94 M2–M4 real-data acceptance run.

Nothing in this module performs I/O: no HTTP, no Docker, no database.  The runner in
``scripts/realdata/run_m2m4.py`` feeds it observations and receives the dataclasses and Markdown back,
which keeps result aggregation, report rendering and manifest verification unit-testable offline.

The manifest rules mirror ``contracts/openapi.yaml#/components/schemas/ExportManifest``:

* ``files[]`` lists every archive member with its relative path, SHA-256 and byte length;
* ``manifest.json`` itself is *not* listed (it cannot contain its own hash) but must be present and
  must equal the canonical serialisation of the manifest payload;
* ``items[]`` is the catalogue: codes are unique, ordered by ``sort_order`` and every entry that is not
  ``generated`` must carry a reason (``ExportItem.reason``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from io import BytesIO
from typing import Any, Literal
from zipfile import BadZipFile, ZipFile

MANIFEST_NAME = "manifest.json"

#: Keys that are not part of the hashed manifest payload (``manifest_sha256`` is the hash itself).
UNHASHED_MANIFEST_KEYS = frozenset({"manifest_sha256"})

#: ``ExportItemStatus`` values that require a ``reason`` (contract: status != generated).
NON_GENERATED_STATUSES = frozenset({"manual_required", "not_applicable", "failed"})

StepState = Literal["pass", "fail", "blocked"]


# --------------------------------------------------------------------------- result model


@dataclass
class StepRecord:
    """One API interaction recorded for the report table."""

    flow_id: str
    index: int
    title: str
    request: str = ""
    http_status: int | None = None
    error_code: str | None = None
    expected: str = ""
    actual: str = ""
    ok: bool = False
    blocked: bool = False
    external: bool = False
    duration_ms: int = 0
    attempts: int = 1
    note: str = ""
    root_cause: str = ""
    log_hint: tuple[str, ...] = ()
    trace_id: str | None = None

    @property
    def state(self) -> StepState:
        if self.blocked:
            return "blocked"
        return "pass" if self.ok else "fail"

    @property
    def status_label(self) -> str:
        if self.state == "blocked":
            return "阻塞"
        if self.state == "pass":
            return "通过"
        return "失败（外部原因）" if self.external else "失败"

    @property
    def http_label(self) -> str:
        if self.http_status is None:
            return "—"
        if self.error_code:
            return f"{self.http_status} {self.error_code}"
        return str(self.http_status)


@dataclass
class FlowResult:
    """All steps of one acceptance flow plus the numbers read out of the API."""

    id: str
    title: str
    goal: str = ""
    project_id: str | None = None
    steps: list[StepRecord] = field(default_factory=list)
    observations: list[tuple[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def add(self, step: StepRecord) -> StepRecord:
        self.steps.append(step)
        return step

    def observe(self, label: str, value: Any) -> None:
        self.observations.append((label, _render_value(value)))

    @property
    def passed_count(self) -> int:
        return sum(1 for step in self.steps if step.state == "pass")

    @property
    def failed_count(self) -> int:
        return sum(1 for step in self.steps if step.state == "fail")

    @property
    def blocked_count(self) -> int:
        return sum(1 for step in self.steps if step.state == "blocked")

    @property
    def ok(self) -> bool:
        return bool(self.steps) and self.failed_count == 0 and self.blocked_count == 0

    @property
    def status_label(self) -> str:
        if not self.steps:
            return "未执行"
        if self.ok:
            return "通过"
        if self.failed_count == 0:
            return "阻塞"
        return "失败"


@dataclass(frozen=True)
class RunSummary:
    flows: int
    flows_ok: int
    flows_failed: int
    steps: int
    passed: int
    failed: int
    blocked: int
    external: int

    @property
    def ok(self) -> bool:
        return self.flows > 0 and self.flows_ok == self.flows


def summarize(flows: Sequence[FlowResult]) -> RunSummary:
    """Counters used by the report's summary table."""
    steps = [step for flow in flows for step in flow.steps]
    return RunSummary(
        flows=len(flows),
        flows_ok=sum(1 for flow in flows if flow.ok),
        flows_failed=sum(1 for flow in flows if not flow.ok),
        steps=len(steps),
        passed=sum(1 for step in steps if step.state == "pass"),
        failed=sum(1 for step in steps if step.state == "fail"),
        blocked=sum(1 for step in steps if step.state == "blocked"),
        external=sum(1 for step in steps if step.external),
    )


# --------------------------------------------------------------------------- failure list


@dataclass
class FailureEntry:
    """One row of the report's 失败清单.  AC2 requires all four fields to be non-empty."""

    id: str
    flow_id: str
    flow_title: str
    title: str
    symptom: str
    http: str
    logs: list[str] = field(default_factory=list)
    root_cause: str = ""
    suggested_fix: str = ""

    def missing_fields(self) -> list[str]:
        missing: list[str] = []
        if not self.symptom.strip():
            missing.append("symptom")
        if not self.http.strip() or self.http.strip() == "—":
            missing.append("http")
        if not [line for line in self.logs if line.strip()]:
            missing.append("logs")
        if not self.root_cause.strip():
            missing.append("root_cause")
        return missing


def failure_entries(
    flows: Sequence[FlowResult],
    *,
    log_provider: Callable[[Sequence[str]], list[str]] | None = None,
) -> list[FailureEntry]:
    """Turn every failed step into a failure entry, numbering them F1..Fn in flow order."""
    entries: list[FailureEntry] = []
    for flow in flows:
        for step in flow.steps:
            if step.state != "fail":
                continue
            logs = list(log_provider(step.log_hint)) if log_provider is not None else []
            entries.append(
                FailureEntry(
                    id=f"F{len(entries) + 1}",
                    flow_id=flow.id,
                    flow_title=flow.title,
                    title=f"{flow.id}-{step.index} {step.title}",
                    symptom=step.actual or step.expected,
                    http=step.http_label,
                    logs=logs,
                    root_cause=step.root_cause,
                )
            )
    return entries


def validate_failures(entries: Sequence[FailureEntry]) -> list[str]:
    """Return one human-readable problem per failure entry missing an AC2 field."""
    problems = [
        f"{entry.id} 缺少 {', '.join(missing)}"
        for entry in entries
        for missing in [entry.missing_fields()]
        if missing
    ]
    return problems


def extract_log_evidence(source: str, keywords: Sequence[str], limit: int = 6) -> list[str]:
    """Keep the most recent log lines that mention any keyword (case-insensitive), trimmed and unique."""
    wanted = [keyword.lower() for keyword in keywords if keyword]
    if not wanted:
        return []
    matched: list[str] = []
    for raw in source.splitlines():
        line = raw.strip()
        if not line:
            continue
        lowered = line.lower()
        if any(keyword in lowered for keyword in wanted) and line not in matched:
            matched.append(line)
    return matched[-limit:] if limit > 0 else matched


# --------------------------------------------------------------------------- statistics


def _decimal_ratio(part: int, total: int) -> Decimal | None:
    if total <= 0:
        return None
    return (Decimal(part) / Decimal(total)).quantize(Decimal("0.0001"))


def fact_stats(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Total / per-verify-status counts and the verified ratio (``verified`` + ``verified_fuzzy``)."""
    counts = {"verified": 0, "verified_fuzzy": 0, "unverified": 0}
    for item in items:
        status = str(item.get("verify_status") or "unverified")
        counts[status] = counts.get(status, 0) + 1
    verified = counts["verified"] + counts["verified_fuzzy"]
    return {
        "total": len(items),
        "verified": counts["verified"],
        "verified_fuzzy": counts["verified_fuzzy"],
        "unverified": counts["unverified"],
        "verified_ratio": _decimal_ratio(verified, len(items)),
    }


def format_ratio(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return f"{value:.2%}"


def flag_stats(items: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Per-rule counters (``total``/``hit``/``data_insufficient``/``open``/``confirmed``/``dismissed``)."""
    stats: dict[str, dict[str, int]] = {}
    for item in items:
        rule_id = str(item.get("rule_id") or "?")
        bucket = stats.setdefault(
            rule_id,
            {
                "total": 0,
                "hit": 0,
                "data_insufficient": 0,
                "open": 0,
                "confirmed": 0,
                "dismissed": 0,
            },
        )
        bucket["total"] += 1
        outcome = str(item.get("outcome") or "")
        if outcome in bucket:
            bucket[outcome] += 1
        review_status = str(item.get("review_status") or "")
        if review_status in bucket:
            bucket[review_status] += 1
    return {rule_id: stats[rule_id] for rule_id in sorted(stats)}


def rule_coverage(summary: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """``GET /rule-runs/latest`` coverage rows keyed by rule id (stable order)."""
    rows: dict[str, dict[str, Any]] = {}
    for row in summary.get("coverage") or []:
        if isinstance(row, Mapping):
            rule_id = str(row.get("rule_id") or "?")
            rows[rule_id] = {
                "title": str(row.get("title") or ""),
                "targets": int(row.get("targets") or 0),
                "targets_with_data": int(row.get("targets_with_data") or 0),
                "hits": int(row.get("hits") or 0),
                "data_insufficient": int(row.get("data_insufficient") or 0),
            }
    return {rule_id: rows[rule_id] for rule_id in sorted(rows)}


def private_processing_audit(
    observations: Sequence[Mapping[str, Any]],
    *,
    local_model_available: bool = True,
    cloud_calls: int | None = None,
) -> list[str]:
    """Flag private documents that were (or may have been) sent to a cloud model.

    Each observation carries ``doc_type``, ``route`` (``local``/``cloud``/``failed``/``unknown``),
    ``succeeded`` and optionally ``error_code``.  Per the task's edge case, *any* cloud route for a
    private document is a data-security failure, whether or not the call returned successfully; a
    success that cannot be attributed to the local model while vLLM is down is equally a violation —
    unless ``cloud_calls`` (cloud-model ``llm usage`` lines logged by vault-worker during the flow) proves
    there was no cloud call at all (e.g. a deduplicated upload that needed no LLM).
    """
    violations: list[str] = []
    for observation in observations:
        doc_type = str(observation.get("doc_type") or "?")
        route = str(observation.get("route") or "unknown").lower()
        if route == "cloud":
            violations.append(f"{doc_type}: 私有资料发往云端模型（route=cloud）")
        elif (
            route == "unknown"
            and observation.get("succeeded") is True
            and not local_model_available
            and cloud_calls != 0
        ):
            violations.append(f"{doc_type}: 本地模型不可用时仍抽取成功，无法证明未走云端")
    if cloud_calls:
        violations.append(f"vault-worker 在本流程中调用了云端模型 {cloud_calls} 次")
    return violations


# --------------------------------------------------------------------------- manifest verification


@dataclass
class ManifestCheck:
    ok: bool
    problems: list[str]
    files_checked: int = 0
    items_checked: int = 0
    tampered: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        if self.ok:
            return f"OK（{self.files_checked} 个文件，{self.items_checked} 个目录项）"
        return "FAIL：" + "；".join(self.problems[:6])


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    """Deterministic manifest bytes excluding the self-referencing ``manifest_sha256``."""
    payload = {key: value for key, value in manifest.items() if key not in UNHASHED_MANIFEST_KEYS}
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")


def verify_manifest(zip_bytes: bytes, manifest: Mapping[str, Any]) -> ManifestCheck:
    """Re-hash an export zip against its manifest and report every offending path.

    A correct package yields ``ok=True`` and empty problem lists.  A tampered member is reported by
    its exact archive path in ``problems`` and ``tampered`` (AC3).
    """
    problems: list[str] = []
    tampered: list[str] = []
    missing: list[str] = []
    extra: list[str] = []
    files_checked = 0

    try:
        archive = ZipFile(BytesIO(zip_bytes))
    except (BadZipFile, OSError) as exc:
        return ManifestCheck(ok=False, problems=[f"zip: {type(exc).__name__}"])

    with archive:
        names = {name for name in archive.namelist() if not name.endswith("/")}
        listed: set[str] = set()
        for entry in manifest.get("files") or []:
            if not isinstance(entry, Mapping):
                problems.append("files: 非对象条目")
                continue
            path = str(entry.get("path") or "")
            files_checked += 1
            listed.add(path)
            if path not in names:
                missing.append(path)
                problems.append(f"missing:{path}")
                continue
            data = archive.read(path)
            size = entry.get("bytes")
            if _sha256(data) != str(entry.get("sha256") or "") or (
                size is not None and len(data) != int(size)
            ):
                tampered.append(path)
                problems.append(f"tampered:{path}")

        for name in sorted(names - listed - {MANIFEST_NAME}):
            extra.append(name)
            problems.append(f"extra:{name}")

        items_checked = _check_items(manifest.get("items") or [], problems)

        if MANIFEST_NAME not in names:
            problems.append(f"missing:{MANIFEST_NAME}")
            missing.append(MANIFEST_NAME)
        else:
            embedded_raw = archive.read(MANIFEST_NAME)
            try:
                embedded = json.loads(embedded_raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                problems.append(f"manifest:{MANIFEST_NAME} 无法解析")
                embedded = None
            if isinstance(embedded, Mapping):
                if embedded_raw != canonical_manifest_bytes(embedded):
                    problems.append(f"manifest:{MANIFEST_NAME} 非规范序列化")
                if embedded.get("files") != manifest.get("files"):
                    problems.append(f"manifest:{MANIFEST_NAME} files[] 与接口不一致")
                claimed = manifest.get("manifest_sha256")
                if claimed and str(claimed) != _sha256(canonical_manifest_bytes(embedded)):
                    problems.append(f"manifest:{MANIFEST_NAME} manifest_sha256 不匹配")

    return ManifestCheck(
        ok=not problems,
        problems=list(dict.fromkeys(problems)),
        files_checked=files_checked,
        items_checked=items_checked,
        tampered=tampered,
        missing=missing,
        extra=extra,
    )


def _check_items(items: Sequence[Any], problems: list[str]) -> int:
    """Catalogue numbering: unique codes, ascending sort_order, reason when not generated."""
    codes: set[str] = set()
    previous_order: int | None = None
    checked = 0
    for item in items:
        if not isinstance(item, Mapping):
            problems.append("items: 非对象条目")
            continue
        checked += 1
        code = str(item.get("code") or "")
        if not code:
            problems.append("items: 缺少目录编号")
        elif code in codes:
            problems.append(f"item:{code} 编号重复")
        codes.add(code)
        try:
            order = int(str(item.get("sort_order")))
        except (TypeError, ValueError):
            problems.append(f"item:{code or '?'} sort_order 非整数")
            order = None
        if order is not None:
            if previous_order is not None and order <= previous_order:
                problems.append(f"item:{code or '?'} sort_order 未递增")
            previous_order = order
        status = str(item.get("status") or "")
        if status in NON_GENERATED_STATUSES and not str(item.get("reason") or "").strip():
            problems.append(f"item:{code or '?'} 状态 {status} 缺少 reason")
    return checked


# --------------------------------------------------------------------------- rendering


def _cell(value: Any) -> str:
    text = _render_value(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _render_value(value: Any) -> str:
    if isinstance(value, Decimal):
        return f"{value}"
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines.extend("| " + " | ".join(_cell(cell) for cell in row) + " |" for row in rows)
    return lines


def render_report(
    *,
    flows: Sequence[FlowResult],
    failures: Sequence[FailureEntry],
    meta: Mapping[str, Any],
) -> str:
    """Render the complete ``docs/realdata-report.md`` body (pure: same input → same output)."""
    summary = summarize(flows)
    lines: list[str] = []
    lines.append("# M2–M4 真实数据验收报告（T94）")
    lines.append("")
    lines.append(
        "本报告由 `python scripts/realdata/run_m2m4.py` 对本机运行中的系统实跑生成；"
        "所有请求都经 gateway `/api/v1`，没有直接读写数据库。"
    )
    lines.append("")
    lines.extend(_table(["项目", "值"], meta_rows(meta)))
    lines.append("")
    environment_notes = meta.get("environment_note")
    if environment_notes:
        lines.append("## 运行环境与已绕过的问题")
        lines.append("")
        notes = [environment_notes] if isinstance(environment_notes, str) else list(environment_notes)
        lines.extend(f"- {note}" for note in notes)
        lines.append("")

    lines.append("## 汇总")
    lines.append("")
    lines.extend(
        _table(
            ["流程", "结果", "步骤", "通过", "失败", "阻塞"],
            [
                [
                    f"{flow.id} {flow.title}",
                    flow.status_label,
                    len(flow.steps),
                    flow.passed_count,
                    flow.failed_count,
                    flow.blocked_count,
                ]
                for flow in flows
            ],
        )
    )
    lines.append("")
    lines.append(
        f"合计 {summary.flows} 个流程、{summary.steps} 个步骤：通过 {summary.passed}、"
        f"失败 {summary.failed}（其中外部原因 {summary.external}）、阻塞 {summary.blocked}。"
        "失败的根因汇总见文末「失败清单」。"
    )
    lines.append("")

    for flow in flows:
        lines.extend(_render_flow(flow))

    lines.append("## 失败清单")
    lines.append("")
    if not failures:
        lines.append("无失败项。")
        lines.append("")
    for entry in failures:
        lines.extend(_render_failure(entry))

    problems = validate_failures(failures)
    if problems:
        lines.append("> ⚠️ 失败清单缺字段：" + "；".join(problems))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def meta_rows(meta: Mapping[str, Any]) -> list[list[str]]:
    ordered = (
        "generated_at",
        "started_at",
        "base_url",
        "org",
        "group",
        "git_commit",
        "python",
        "plugins",
        "run_note",
    )
    rows = [[label, _render_value(meta[label])] for label in ordered if label in meta]
    rows.extend(
        [str(key), _render_value(value)]
        for key, value in meta.items()
        if key not in ordered and key != "environment_note"
    )
    return rows


def _render_flow(flow: FlowResult) -> list[str]:
    lines = [f"## 流程 {flow.id}：{flow.title}", ""]
    if flow.goal:
        lines.extend([flow.goal, ""])
    if flow.project_id:
        lines.extend([f"项目：`{flow.project_id}`", ""])
    if flow.steps:
        lines.extend(
            _table(
                ["#", "步骤", "请求", "状态", "预期", "实际", "耗时"],
                [
                    [
                        step.index,
                        step.title,
                        step.request,
                        step.http_label,
                        step.expected,
                        step.actual + (f"（{step.note}）" if step.note else ""),
                        f"{step.duration_ms} ms",
                    ]
                    for step in flow.steps
                ],
            )
        )
        lines.append("")
    if flow.observations:
        lines.append("观察数据：")
        lines.append("")
        lines.extend(_table(["指标", "值"], flow.observations))
        lines.append("")
    if flow.notes:
        lines.extend([f"- {note}" for note in flow.notes])
        lines.append("")
    return lines


def _render_failure(entry: FailureEntry) -> list[str]:
    lines = [f"### {entry.id} {entry.title}", ""]
    lines.append(f"- **现象**：{entry.symptom}")
    lines.append(f"- **HTTP 状态与错误码**：{entry.http}")
    if entry.logs:
        lines.append("- **相关日志**：")
        lines.append("")
        lines.append("```")
        lines.extend(entry.logs)
        lines.append("```")
    else:
        lines.append("- **相关日志**：（未采集到关键行）")
    lines.append(f"- **根因所在文件**：{entry.root_cause}")
    if entry.suggested_fix:
        lines.append(f"- **建议改法**：{entry.suggested_fix}")
    lines.append("")
    return lines


__all__ = [
    "MANIFEST_NAME",
    "FailureEntry",
    "FlowResult",
    "ManifestCheck",
    "RunSummary",
    "StepRecord",
    "canonical_manifest_bytes",
    "extract_log_evidence",
    "fact_stats",
    "failure_entries",
    "flag_stats",
    "format_ratio",
    "meta_rows",
    "private_processing_audit",
    "render_report",
    "rule_coverage",
    "summarize",
    "validate_failures",
    "verify_manifest",
]
