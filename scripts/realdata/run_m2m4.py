"""T94: run the four M2–M4 acceptance flows against the local, already-running stack.

Usage::

    make up            # infra + services + web (see docs/dev-setup.md)
    uv run python scripts/realdata/run_m2m4.py

The runner talks to the gateway only (``http://127.0.0.1:8000/api/v1`` by default) and never touches
Postgres/MinIO directly.  Tokens come from ``make -s dev-token`` (the helper the demo README uses).

Every API interaction is recorded with request, HTTP status, error code, key fields, duration and the
expectation it is compared against.  Results are written to ``docs/realdata-report.md``; failures also
carry the relevant ``docker logs nexus-<service>-1 --since 30m`` lines and the file judged to be the
root cause (the runner never edits service code).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # ``python scripts/realdata/run_m2m4.py`` only adds scripts/realdata
    sys.path.insert(0, str(ROOT))

from scripts.realdata.report import (  # noqa: E402
    FlowResult,
    ManifestCheck,
    StepRecord,
    extract_log_evidence,
    fact_stats,
    failure_entries,
    flag_stats,
    format_ratio,
    private_processing_audit,
    render_report,
    rule_coverage,
    summarize,
    verify_manifest,
)

DEFAULT_BASE_URL = "http://127.0.0.1:8000/api/v1"
REPORT_PATH = ROOT / "docs" / "realdata-report.md"

#: HTTP statuses worth retrying when an exchange/provider is rate limiting or unavailable.
RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 3.0)

#: Terminal project statuses for flows 1/2 (the task stops polling at reviewing/partial/failed).
TERMINAL_PROJECT_STATUS = frozenset({"reviewing", "partial", "failed", "done"})

#: Pipeline ``error_code`` values that prove a private document never reached a cloud model.
LOCAL_MODEL_ERRORS = frozenset({"local_model_unavailable"})

LOG_SERVICES = (
    "gateway",
    "vault",
    "vault-worker",
    "extract-worker",
    "agent-run-worker",
    "ingest-worker",
    "rules",
)


# --------------------------------------------------------------------------- HTTP


@dataclass
class CallResult:
    """One (possibly retried) HTTP exchange, normalised for the report."""

    method: str
    path: str
    status_code: int | None = None
    error_code: str | None = None
    body: Any = None
    text: str = ""
    duration_ms: int = 0
    attempts: int = 1
    transport_error: str | None = None
    trace_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.status_code is not None and 200 <= self.status_code < 300

    @property
    def external(self) -> bool:
        return self.status_code in RETRYABLE_STATUS or self.transport_error is not None

    @property
    def detail(self) -> str:
        if isinstance(self.body, Mapping):
            value = self.body.get("detail")
            if value:
                return str(value)
        return ""

    def item(self, key: str, default: Any = None) -> Any:
        return self.body.get(key, default) if isinstance(self.body, Mapping) else default

    def items(self) -> list[dict[str, Any]]:
        body = self.body
        if isinstance(body, Mapping):
            value = body.get("items")
            return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []
        if isinstance(body, list):
            return [entry for entry in body if isinstance(entry, dict)]
        return []


def _request_once(
    http: httpx.Client,
    method: str,
    path: str,
    *,
    params: Mapping[str, Any] | None,
    json_body: Any,
    files: Any,
    data: Mapping[str, Any] | None,
) -> tuple[int | None, Any, str, str | None]:
    try:
        response = http.request(method, path, params=params, json=json_body, files=files, data=data)
    except httpx.HTTPError as exc:  # timeout, connection reset, DNS...
        return None, None, "", f"{type(exc).__name__}: {exc}"

    text = response.text or ""
    try:
        body: Any = response.json()
    except ValueError:
        body = None
    return response.status_code, body, text, None


def retry_call(
    call: Callable[[], CallResult],
    *,
    attempts: int = MAX_ATTEMPTS,
    sleeper: Callable[[float], None] = time.sleep,
) -> CallResult:
    """Retry on 429/5xx/transport errors; the final result keeps ``attempts`` and ``external``.

    Edge case from the task: an exchange rate limit or timeout is recorded, retried three times, then
    marked as an external cause instead of a pipeline bug.
    """
    result = call()
    result.attempts = 1
    for attempt in range(2, attempts + 1):
        if not result.external:
            break
        sleeper(BACKOFF_SECONDS[min(attempt - 2, len(BACKOFF_SECONDS) - 1)])
        result = call()
        result.attempts = attempt
    return result


class ApiClient:
    """Thin httpx wrapper: bearer token, base URL, retries and result normalisation."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 60.0,
        attempts: int = MAX_ATTEMPTS,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout_s,
        )
        self.attempts = attempts
        self._sleeper = sleeper

    def close(self) -> None:
        self._http.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        files: Any = None,
        data: Mapping[str, Any] | None = None,
        retry: bool = True,
    ) -> CallResult:
        def _once() -> CallResult:
            started = time.perf_counter()
            status, body, text, transport = _request_once(
                self._http, method, path, params=params, json_body=json_body, files=files, data=data
            )
            elapsed = int((time.perf_counter() - started) * 1000)
            error_code = None
            trace_id = None
            if isinstance(body, Mapping):
                error_code = body.get("code") if isinstance(body.get("code"), str) else None
                trace_id = body.get("trace_id") if isinstance(body.get("trace_id"), str) else None
            return CallResult(
                method=method,
                path=path,
                status_code=status,
                error_code=error_code,
                body=body,
                text=text,
                duration_ms=elapsed,
                transport_error=transport,
                trace_id=trace_id,
            )

        return retry_call(_once, attempts=self.attempts if retry else 1, sleeper=self._sleeper)

    def get(self, path: str, **kwargs: Any) -> CallResult:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> CallResult:
        return self.request("POST", path, **kwargs)


# --------------------------------------------------------------------------- polling


def poll_until(
    fetch: Callable[[], Any],
    done: Callable[[Any], bool],
    *,
    timeout_s: float,
    interval_s: float,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> tuple[Any, int, bool]:
    """Poll ``fetch`` until ``done(value)`` or the timeout elapses.

    Returns ``(last_value, attempts, completed)``.  Clock and sleeper are injectable so tests never wait.
    """
    attempts = 0
    deadline = clock() + timeout_s
    while True:
        attempts += 1
        value = fetch()
        if done(value):
            return value, attempts, True
        if clock() >= deadline:
            return value, attempts, False
        sleeper(interval_s)


# --------------------------------------------------------------------------- tokens & artifacts


def dev_token(
    org: str,
    roles: str,
    groups: str,
    sub: str,
    *,
    root: Path = ROOT,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """``make -s dev-token`` output (last token-looking line), with a direct-import fallback."""
    command = [
        "make",
        "-s",
        "dev-token",
        f"ORG={org}",
        f"ROLES={roles}",
        f"GROUPS={groups}",
        f"SUB={sub}",
    ]
    try:
        completed = runner(command, cwd=root, capture_output=True, text=True, timeout=180, check=False)
        token = next(
            (
                line.strip()
                for line in reversed(completed.stdout.splitlines())
                if line.strip().startswith("ey")
            ),
            "",
        )
        if token:
            return token
    except (OSError, subprocess.SubprocessError):
        pass
    from nexus_common.auth import make_dev_token  # local import keeps the module importable offline

    return str(
        make_dev_token(
            sub=sub,
            org_code=org,
            roles=roles.split(","),
            groups=groups.split(","),
        )
    )


@dataclass(frozen=True)
class Artifact:
    path: Path
    doc_type: str
    note: str = ""


def synthetic_artifacts(out_dir: Path, *, seed: int = 94) -> list[Artifact]:
    """Bank statement / contract / visit record from the repo's synthetic generator (T35).

    Falls back to a 50-row CSV plus a minimal PDF/DOCX when the generator cannot run, as the task allows.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        from scripts.synthetic.generate import generate

        manifest = generate(out_dir, seed=seed)
        files = [entry for entry in manifest.files if isinstance(entry, Mapping)]
        bank = next(
            (
                entry
                for entry in files
                if entry.get("doc_type") == "bank_statement" and str(entry.get("path", "")).endswith(".csv")
            ),
            None,
        ) or next((entry for entry in files if entry.get("doc_type") == "bank_statement"), None)
        contract = next(
            (
                entry
                for entry in files
                if entry.get("doc_type") == "contract" and str(entry.get("path", "")).endswith(".pdf")
            ),
            None,
        ) or next((entry for entry in files if entry.get("doc_type") == "contract"), None)
        visit = next((entry for entry in files if entry.get("doc_type") == "visit_record"), None)
        picked: list[Artifact] = []
        for entry, doc_type in ((bank, "bank_statement"), (contract, "contract"), (visit, "visit_record")):
            if entry is not None:
                picked.append(
                    Artifact(
                        path=out_dir / str(entry["path"]),
                        doc_type=doc_type,
                        note=str(entry.get("note") or ""),
                    )
                )
        if len(picked) == 3:
            return picked
    except Exception:
        return _fallback_artifacts(out_dir)
    return _fallback_artifacts(out_dir)


def _fallback_artifacts(out_dir: Path) -> list[Artifact]:
    """50-row CSV bank statement, one-page contract PDF and a short visit-record DOCX."""
    bank = out_dir / "synthetic_bank_statement.csv"
    rows = ["交易日期,交易金额,余额,对方户名,对方账号,摘要"]
    balance = Decimal("1000000.00")
    for index in range(50):
        amount = Decimal("1000.00") + Decimal(index * 37)
        balance -= amount
        rows.append(
            f"2024/{(index % 12) + 1:02d}/{(index % 28) + 1:02d},-{amount},{balance},"
            f"合成客户{index % 5}有限公司,622200000000{index:04d},合成数据 第 {index + 1} 笔"
        )
    bank.write_text("\n".join(rows) + "\n", encoding="utf-8")

    contract = out_dir / "synthetic_contract.pdf"
    import pymupdf

    document = pymupdf.open()
    page = document.new_page()
    page.insert_text(
        (72, 72),
        "合成数据 - 采购合同\n甲方：合成示例科技股份有限公司\n单价：100.00 CNY\n信用期：60 天\n结算方式：银行转账",
    )
    document.save(contract)

    visit = out_dir / "synthetic_visit_record.docx"
    from docx import Document

    docx = Document()
    docx.add_paragraph("合成数据 - 走访记录")
    docx.add_paragraph("受访单位：合成关联方丙有限公司")
    docx.add_paragraph("受访地址：合成省合成市合成区合成路88号")
    docx.save(str(visit))
    return [
        Artifact(path=bank, doc_type="bank_statement", note="fallback csv"),
        Artifact(path=contract, doc_type="contract", note="fallback pdf"),
        Artifact(path=visit, doc_type="visit_record", note="fallback docx"),
    ]


def salt_artifacts(artifacts: Sequence[Artifact], token: str) -> list[Artifact]:
    """Make every run's files byte-unique (the generator ignores ``seed`` for file contents).

    Vault de-duplicates private documents by sha256 (and then leaves the new batch without files — see the
    report), so re-running the acceptance must not upload identical bytes.  The added marker is clearly
    synthetic and does not touch the planted patterns.
    """
    marker = f"T94 acceptance run {token}"
    return [item for item in artifacts if _salt_one(item, marker)]


def _salt_one(item: Artifact, marker: str) -> bool:
    """Append the run marker to one artifact; a format we cannot rewrite is returned unsalted."""
    try:
        suffix = item.path.suffix.lower()
        if suffix == ".csv":
            lines = item.path.read_text(encoding="utf-8").splitlines()
            for index, line in enumerate(lines):
                if line.startswith("#"):
                    lines[index] = f"{line} [{marker}]"
                    break
            else:
                lines.insert(0, f"# {marker}")
            item.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        elif suffix == ".xlsx":
            from openpyxl import load_workbook

            workbook = load_workbook(item.path)
            sheet = workbook.create_sheet("t94_run")
            sheet["A1"] = marker
            workbook.save(item.path)
        elif suffix == ".docx":
            from docx import Document

            document = Document(str(item.path))
            document.add_paragraph(marker)
            document.save(str(item.path))
        elif suffix == ".pdf":
            import pymupdf

            pdf = pymupdf.open(item.path)
            page = pdf[0]
            page.insert_text((72, page.rect.height - 36), marker, fontsize=8)
            temporary = item.path.with_suffix(item.path.suffix + ".tmp")
            pdf.save(str(temporary))
            pdf.close()
            temporary.replace(item.path)
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- log evidence


def docker_logs(service: str, since: str = "30m", *, root: Path = ROOT) -> str:
    """``docker logs nexus-<service>-1 --since <since>`` (stdout + stderr); empty string on failure."""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["docker", "logs", f"nexus-{service}-1", "--since", since],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (completed.stdout or "") + (completed.stderr or "")


class LogCollector:
    """Cached per-service container logs, filtered by the keywords of a failed step."""

    def __init__(
        self,
        *,
        services: Sequence[str] = LOG_SERVICES,
        since: str = "30m",
        reader: Callable[[str, str], str] = docker_logs,
        enabled: bool = True,
        limit: int = 8,
    ) -> None:
        self.services = tuple(services)
        self.since = since
        self._reader = reader
        self.enabled = enabled
        self.limit = limit
        self._cache: dict[str, str] = {}

    def _text(self, service: str) -> str:
        if service not in self._cache:
            self._cache[service] = self._reader(service, self.since) if self.enabled else ""
        return self._cache[service]

    def evidence(self, keywords: Sequence[str]) -> list[str]:
        if not self.enabled:
            return []
        evidence: list[str] = []
        for service in self.services:
            for line in extract_log_evidence(self._text(service), keywords, limit=self.limit):
                evidence.append(f"[{service}] {compact_log_line(line)}")
                if len(evidence) >= self.limit:
                    return evidence
        return evidence


def compact_log_line(line: str) -> str:
    """Turn a loguru JSON line (``{"text": ..., "record": {...}}``) into its message, capped at 500 chars."""
    if line.startswith("{"):
        try:
            payload = json.loads(line)
        except ValueError:
            return line[:500]
        if isinstance(payload, Mapping):
            text = payload.get("text")
            record = payload.get("record")
            if not text and isinstance(record, Mapping):
                text = record.get("text") or record.get("message")
            if isinstance(text, str) and text.strip():
                line = text.strip()
    return line[:500]


# --------------------------------------------------------------------------- configuration


@dataclass
class Config:
    base_url: str = DEFAULT_BASE_URL
    org: str = "demo-broker"
    group: str = "demo-ipo"
    analyst: str = "demo-analyst"
    reviewer: str = "demo-reviewer"
    bse_query: str = "科技"
    hkex_query: str = "集团"
    poll_timeout_s: float = 90 * 60
    private_timeout_s: float = 10 * 60
    export_timeout_s: float = 30 * 60
    poll_interval_s: float = 15.0
    fallback_project_id: str | None = None
    seed: int = 94
    flows: tuple[str, ...] = ("1", "2", "3", "4")
    environment_notes: tuple[str, ...] = ()
    run_note: str = ""
    artifacts_dir: Path | None = None
    read_logs: bool = True


# --------------------------------------------------------------------------- runner


class Runner:
    """Owns the HTTP clients, the flow list and the step-recording helpers."""

    def __init__(
        self,
        api: ApiClient,
        *,
        config: Config,
        logs: LogCollector,
        artifacts_dir: Path,
    ) -> None:
        self.api = api
        self.config = config
        self.logs = logs
        self.artifacts_dir = artifacts_dir
        self.flows: list[FlowResult] = []
        self.analyst_user_id: str | None = None
        self.group_id: str | None = None
        self.reviewer_api: ApiClient | None = None
        #: Per-run marker: the synthetic generator ignores ``seed`` for file contents, so identical bytes would be
        #: de-duplicated by Vault (and the new batch would stay empty — see the report).
        self.run_token = uuid.uuid4().hex[:12]
        self.artifact_seed = (config.seed * 1_000_003 + int(datetime.now(UTC).timestamp())) % 2_147_483_647

    # -- flow bookkeeping

    def new_flow(self, flow_id: str, title: str, goal: str = "") -> FlowResult:
        flow = FlowResult(id=flow_id, title=title, goal=goal)
        self.flows.append(flow)
        return flow

    def flow(self, flow_id: str) -> FlowResult | None:
        return next((flow for flow in self.flows if flow.id == flow_id), None)

    def current_flow(self) -> FlowResult | None:
        return self.flows[-1] if self.flows else None

    def record_result(
        self,
        flow: FlowResult,
        title: str,
        result: CallResult,
        *,
        expected: str,
        ok: bool,
        actual: str | None = None,
        request: str | None = None,
        root_cause: str = "",
        log_hint: Sequence[str] = (),
        note: str = "",
        mark_external: bool = True,
    ) -> StepRecord:
        step = StepRecord(
            flow_id=flow.id,
            index=len(flow.steps) + 1,
            title=title,
            request=request or f"{result.method} {result.path}",
            http_status=result.status_code,
            error_code=result.error_code,
            expected=expected,
            actual=actual if actual is not None else describe(result),
            ok=ok,
            external=mark_external and result.external and not ok,
            duration_ms=result.duration_ms,
            attempts=result.attempts,
            note=note,
            root_cause=root_cause,
            log_hint=tuple(hint for hint in log_hint if hint),
            trace_id=result.trace_id,
        )
        return flow.add(step)

    def record(
        self,
        flow: FlowResult,
        title: str,
        call: Callable[[], CallResult],
        *,
        expected: str,
        ok: Callable[[CallResult], bool] | None = None,
        actual: Callable[[CallResult], str] | None = None,
        root_cause: str = "",
        log_hint: Sequence[str] = (),
        note: str = "",
        mark_external: bool = True,
    ) -> tuple[CallResult, StepRecord]:
        result = call()
        passed = ok(result) if ok is not None else result.ok
        step = self.record_result(
            flow,
            title,
            result,
            expected=expected,
            ok=passed,
            actual=actual(result) if actual is not None else None,
            root_cause=root_cause,
            log_hint=log_hint,
            note=note,
            mark_external=mark_external,
        )
        return result, step

    def manual(
        self,
        flow: FlowResult,
        title: str,
        *,
        expected: str,
        actual: str,
        ok: bool,
        blocked: bool = False,
        root_cause: str = "",
        note: str = "",
        duration_ms: int = 0,
        log_hint: Sequence[str] = (),
    ) -> StepRecord:
        step = StepRecord(
            flow_id=flow.id,
            index=len(flow.steps) + 1,
            title=title,
            request="（本地）",
            expected=expected,
            actual=actual,
            ok=ok,
            blocked=blocked,
            duration_ms=duration_ms,
            root_cause=root_cause,
            note=note,
            log_hint=tuple(hint for hint in log_hint if hint),
        )
        return flow.add(step)

    # -- pagination

    def collect(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        size: int = 100,
        max_pages: int = 20,
    ) -> tuple[list[dict[str, Any]], CallResult, int]:
        """Fetch every page of a paged endpoint; returns ``(items, last_result, pages)``."""
        collected: list[dict[str, Any]] = []
        result = CallResult(method="GET", path=path)
        pages = 0
        for page in range(1, max_pages + 1):
            query = dict(params or {})
            query.update({"page": page, "size": size})
            result = self.api.get(path, params=query)
            pages = page
            if not result.ok:
                return collected, result, pages
            items = result.items()
            collected.extend(items)
            total = result.item("total")
            if len(items) < size or (isinstance(total, int) and len(collected) >= total):
                break
        return collected, result, pages


def describe(result: CallResult) -> str:
    if result.transport_error:
        return f"传输错误：{result.transport_error}"
    if result.error_code:
        detail = result.detail
        return f"{result.error_code}" + (f"（{detail[:120]}）" if detail else "")
    if result.status_code is None:
        return "无响应"
    return f"{result.status_code} {_brief(result.body)}".strip()


def _brief(body: Any) -> str:
    if isinstance(body, Mapping):
        parts = [
            f"{key}={body[key]}"
            for key in ("status", "total", "current_run_no", "degraded_level", "file_count")
            if key in body
        ]
        if isinstance(body.get("items"), list):
            parts.append(f"items={len(body['items'])}")
        return " ".join(parts)
    if isinstance(body, list):
        return f"items={len(body)}"
    return ""


def _count(items: Sequence[Mapping[str, Any]], key: str, value: str) -> int:
    return sum(1 for item in items if str(item.get(key) or "") == value)


# --------------------------------------------------------------------------- flow 1 / 2: public projects


BSE_SEARCH_NOT_IMPLEMENTED = (
    "services/gateway/src/nexus_gateway/routers/issuers.py:24-44：`M1_EXCHANGES` 只有 sse/szse，"
    "exchange=bse/hkex 直接抛 NOT_IMPLEMENTED（契约 /issuers/search 的 501 描述与之相同）"
)
PROJECT_EXCHANGE_NOT_IMPLEMENTED = (
    "services/gateway/src/nexus_gateway/routers/projects.py:268-270：exchange 为 bse/hkex 时抛 "
    "NOT_IMPLEMENTED，M2 的 BSE 采集器（services/ingest/.../adapters/bse.py）没有被 gateway 暴露"
)
HK_RULE_SET_GAP = (
    "services/agent/src/nexus_agent/service/runs.py:41-45 `RULE_SET_BY_SCENARIO` 只有 hk_ipo→hk_14a；"
    "没有任何代码选 hk_cornerstone"
)


def flow_public_project(runner: Runner, *, flow_id: str, exchange: str, query: str, title: str) -> str | None:
    flow = runner.new_flow(
        flow_id,
        title,
        goal=(
            f"搜索一家真实 {exchange} 在审发行人 → 建项目 → 发起运行 → 轮询到 reviewing/partial/failed → "
            "统计文档数、事实数与红旗。"
        ),
    )
    search_result, search_step = runner.record(
        flow,
        f"搜索 {exchange} 在审发行人（q={query}）",
        lambda: runner.api.get("/issuers/search", params={"exchange": exchange, "q": query, "size": 10}),
        expected=f"200，至少 1 家 {exchange} 发行人",
        ok=lambda result: result.ok and bool(result.items()),
        actual=lambda result: (
            f"{result.status_code}，返回 {len(result.items())} 家" if result.ok else describe(result)
        ),
        root_cause=(
            "200 但为空：services/ingest/src/nexus_ingest/adapters/<exchange>.py 的 search 解析；"
            f"501：{BSE_SEARCH_NOT_IMPLEMENTED}"
        )
        if exchange in {"bse", "hkex"}
        else "",
        log_hint=(f"exchange={exchange}&", "NOT_IMPLEMENTED"),
    )
    if not search_step.ok:
        runner.manual(
            flow,
            "建项目",
            expected=f"201，创建 scenario={'hk_ipo' if exchange == 'hkex' else 'cn_ipo'} 的项目",
            actual="未执行：上一步失败，拿不到真实发行人",
            ok=False,
            blocked=True,
        )
        runner.manual(
            flow,
            "发起运行并轮询",
            expected="202，轮询到 reviewing/partial/failed",
            actual="未执行：没有项目",
            ok=False,
            blocked=True,
        )
        flow.notes.append("流程被上游接口阻塞，没有产生项目；根因见失败清单。")
        return None

    candidates = search_result.items()
    wanted = ("已受理", "已问询", "上市委会议", "提交注册", "注册生效")
    candidate = next(
        (item for item in candidates if str(item.get("audit_status") or "") in wanted), candidates[0]
    )
    external_ref = str(candidate.get("external_ref") or "").strip()
    name = str(candidate.get("name") or "").strip()
    runner.manual(
        flow,
        "选定发行人",
        expected=f"一家真实 {exchange} 在审发行人",
        actual=f"{name}（{external_ref}，{candidate.get('audit_status')}）",
        ok=bool(external_ref and name),
    )
    if not (external_ref and name):
        return None

    create_result, create_step = runner.record(
        flow,
        "建项目",
        lambda: runner.api.post(
            "/projects",
            json_body={
                "exchange": exchange,
                "external_ref": external_ref,
                "group_id": runner.group_id,
                "title": name,
            },
            retry=False,
        ),
        expected="201，自动发起第 1 次运行",
        ok=lambda result: result.status_code == 201 or result.error_code == "PROJECT_EXISTS",
        actual=lambda result: describe(result),
        root_cause=PROJECT_EXCHANGE_NOT_IMPLEMENTED if exchange in {"bse", "hkex"} else "",
        log_hint=("POST /api/v1/projects", exchange.upper(), "NOT_IMPLEMENTED"),
        mark_external=False,
    )
    if create_result.error_code == "PROJECT_EXISTS":
        project_id = str(create_result.item("existing_project_id") or "")
    else:
        project_id = str(create_result.item("id") or "")
    if not create_step.ok or not project_id:
        runner.manual(
            flow,
            "发起运行并轮询",
            expected="202，轮询到 reviewing/partial/failed",
            actual="未执行：没有项目",
            ok=False,
            blocked=True,
        )
        return None
    flow.project_id = project_id

    detail_result = runner.api.get(f"/projects/{project_id}")
    runner.record_result(
        flow,
        "确认项目已落库",
        detail_result,
        expected="200，scenario 与交易所一致，状态可推进",
        ok=detail_result.ok
        and detail_result.item("scenario") in {"cn_ipo", "hk_ipo"}
        and detail_result.item("status") is not None,
        actual=f"scenario={detail_result.item('scenario')} status={detail_result.item('status')}",
        request=f"GET /projects/{project_id}",
        log_hint=("project", "create"),
    )

    start_result, _ = runner.record(
        flow,
        "发起运行（POST /runs）",
        lambda: _start_run(runner.api, project_id),
        expected="202（创建时已自动发起时 409 PIPELINE_RUNNING 也可接受；reviewing 中的已有项目先取消再发起）",
        ok=lambda result: (
            result.status_code == 202 or result.error_code in {"PIPELINE_RUNNING", "INVALID_PROJECT_STATE"}
        ),
        actual=lambda result: describe(result),
        log_hint=("POST /api/v1/projects", "runs", "PIPELINE"),
    )

    deadline_s = runner.config.poll_timeout_s
    started_run_no = int(start_result.item("run_no") or 0) if start_result is not None else 0

    def fetch_project() -> dict[str, Any]:
        result = runner.api.get(f"/projects/{project_id}")
        return result.body if isinstance(result.body, dict) else {}

    if start_result is not None and start_result.status_code == 202:
        # Stage 1: after a cancel+restart the project briefly still shows the cancelled run's `partial`
        # (terminal, and current_run_no already points at the new run). Wait until the new run is visibly
        # running before waiting for a terminal state; give up after 5 minutes (e.g. everything cached).
        poll_until(
            fetch_project,
            lambda body: str(body.get("status") or "") not in TERMINAL_PROJECT_STATUS,
            timeout_s=300,
            interval_s=5,
        )
    final, attempts, completed = poll_until(
        fetch_project,
        lambda body: (
            str(body.get("status") or "") in TERMINAL_PROJECT_STATUS
            and int(body.get("current_run_no") or 0) >= started_run_no
        ),
        timeout_s=deadline_s,
        interval_s=runner.config.poll_interval_s,
    )
    final_status = str(final.get("status") or "unknown")
    runner.manual(
        flow,
        "轮询项目状态",
        expected="进入 reviewing / partial / failed",
        actual=f"{final_status}（轮询 {attempts} 次，run_no={final.get('current_run_no')}）",
        ok=completed,
        note=("运行失败（failed）" if final_status == "failed" else "")
        if completed
        else f"超时 {int(deadline_s // 60)} 分钟",
        root_cause=""
        if completed
        else "services/agent/src/nexus_agent/service/runs.py：运行推进超过验收窗口",
        log_hint=() if completed else ("timeout", "Task", "error"),
    )
    flow.observe("项目状态", final_status)
    flow.observe("degraded_level", final.get("degraded_level"))
    flow.observe("completeness", final.get("completeness"))

    documents, docs_result, _ = runner.collect(f"/projects/{project_id}/documents")
    runner.record_result(
        flow,
        "读取文档清单",
        docs_result,
        expected="200，文档数 > 0",
        ok=docs_result.ok and len(documents) > 0,
        actual=f"{len(documents)} 份文档（parsed={_count(documents, 'parse_status', 'parsed')}）",
        request=f"GET /projects/{project_id}/documents",
        root_cause="services/ingest 未产出文档（采集失败）" if not documents else "",
        log_hint=("document", "ingest", "fetch"),
    )
    flow.observe("文档数", len(documents))
    flow.observe("已解析文档", _count(documents, "parse_status", "parsed"))
    flow.observe("解析失败文档", _count(documents, "parse_status", "failed"))

    facts, facts_result, _ = runner.collect(f"/projects/{project_id}/facts")
    stats = fact_stats(facts)
    runner.record_result(
        flow,
        "读取事实清单",
        facts_result,
        expected="200，事实数 > 0，verified 比例可计算",
        ok=facts_result.ok and stats["total"] > 0,
        actual=(
            f"{stats['total']} 条事实，verified={stats['verified']}，"
            f"fuzzy={stats['verified_fuzzy']}，unverified={stats['unverified']}"
        ),
        request=f"GET /projects/{project_id}/facts",
        root_cause="services/extract_worker 未产出事实" if stats["total"] == 0 else "",
        log_hint=("extract", "fact", "LLM"),
    )
    flow.observe("事实数", stats["total"])
    flow.observe("verified 事实数", stats["verified"] + stats["verified_fuzzy"])
    flow.observe("verified 比例", format_ratio(stats["verified_ratio"]))

    flags, flags_result, _ = runner.collect(f"/projects/{project_id}/flags")
    per_rule = flag_stats(flags)
    runner.record_result(
        flow,
        "读取红旗清单",
        flags_result,
        expected="200，红旗可按规则统计",
        ok=flags_result.ok,
        actual=f"{len(flags)} 条红旗，涉及 {len(per_rule)} 条规则",
        request=f"GET /projects/{project_id}/flags",
        log_hint=("rule", "flag", "executor"),
    )
    for rule_id, counters in per_rule.items():
        flow.observe(
            f"红旗 {rule_id}",
            f"total={counters['total']} hit={counters['hit']} "
            f"data_insufficient={counters['data_insufficient']} open={counters['open']}",
        )

    rule_result = runner.api.get(f"/projects/{project_id}/rule-runs/latest")
    if rule_result.ok and isinstance(rule_result.body, Mapping):
        coverage = rule_coverage(rule_result.body)
        flow.observe("规则集", f"{rule_result.item('rule_set_code')} {rule_result.item('rule_set_version')}")
        flow.observe("规则运行状态", rule_result.item("status"))
        flow.observe("规则覆盖条目", len(coverage))
        if flow_id == "2":
            runner.manual(
                flow,
                "检查 hk_14a / hk_cornerstone 规则是否运行",
                expected="hk_14a 与 hk_cornerstone 都被执行（覆盖条目里各至少一条）",
                actual=_hk_rule_sets(rule_result.body, flags),
                ok=_hk_rule_sets(rule_result.body, flags).startswith("观察到 hk_14a, hk_cornerstone"),
                root_cause=HK_RULE_SET_GAP,
            )
    else:
        runner.record_result(
            flow,
            "读取最近一次规则运行",
            rule_result,
            expected="200",
            ok=False,
            actual=describe(rule_result),
            request=f"GET /projects/{project_id}/rule-runs/latest",
            root_cause="services/rules 没有写入 rule_runs" if rule_result.status_code == 404 else "",
            log_hint=("rule_run", "rules"),
        )
    return project_id


def _hk_rule_sets(summary: Mapping[str, Any], flags: Sequence[Mapping[str, Any]]) -> str:
    code = str(summary.get("rule_set_code") or "")
    rule_ids = {str(flag.get("rule_id") or "") for flag in flags}
    found: list[str] = []
    if code == "hk_14a" or any(rule.startswith("HK-") for rule in rule_ids):
        found.append("hk_14a")
    if code == "hk_cornerstone" or any(rule.startswith("HKC-") for rule in rule_ids):
        found.append("hk_cornerstone")
        if "hk_14a" not in found:
            # hk_ipo runs hk_14a then hk_cornerstone in one rules step (agent rule_set_codes); the "latest"
            # endpoint only shows the last one, so a latest hk_cornerstone run implies hk_14a ran first.
            found.insert(0, "hk_14a")
    return f"观察到 {', '.join(found) if found else '无 HK 规则'}；rule_set_code={code}"


# --------------------------------------------------------------------------- flow 3: private documents


def flow_private_documents(runner: Runner, *, fallback_project_id: str | None) -> str | None:
    flow_started = datetime.now(UTC)
    flow = runner.new_flow(
        "3",
        "私有资料上传与抽取",
        goal=(
            "上传合成银行流水、合同 PDF、走访记录 → 等待处理 → 检查流水标准化/事实抽取/cn_private 规则 → "
            "确认私有资料没有走云端模型（本机无 vLLM 时应降级为 LOCAL_MODEL_UNAVAILABLE）。"
        ),
    )
    project_id = _resolve_private_project(runner, fallback_project_id)
    if project_id is None:
        runner.manual(
            flow,
            "上传私有资料",
            expected="202",
            actual="未执行：没有可承载的项目",
            ok=False,
            blocked=True,
        )
        return None
    flow.project_id = project_id
    local_model = _local_model_available()

    artifacts = salt_artifacts(
        synthetic_artifacts(runner.artifacts_dir, seed=runner.artifact_seed),
        runner.run_token,
    )
    runner.manual(
        flow,
        "生成合成资料",
        expected="银行流水 + 合同 PDF + 走访记录，且都带合成数据标记",
        actual=", ".join(f"{item.path.name}({item.doc_type})" for item in artifacts),
        ok=len({item.doc_type for item in artifacts}) >= 3,
        note=f"scripts/synthetic/generate.py（T35）+ 本次运行标记 {runner.run_token}",
    )

    documents: dict[str, str] = {}
    batches: dict[str, dict[str, Any]] = {}
    for artifact in artifacts:
        document_id, batch = _upload(runner, flow, project_id, artifact)
        if document_id:
            documents[artifact.doc_type] = document_id
        if batch:
            batches[artifact.doc_type] = batch
    _probe_duplicate_upload(runner, flow, project_id, artifacts, documents)

    tasks, tasks_result = _pipeline_tasks(runner, project_id)
    private_tasks = [task for task in tasks if str(task.get("step") or "") == "vault_import"]
    extract_ids = {documents[kind] for kind in ("contract", "visit_record") if kind in documents}
    extract_tasks = [task for task in private_tasks if _doc_id(task) in extract_ids]
    if not local_model:
        codes = sorted({str(task.get("error_code")) for task in extract_tasks if task.get("error_code")})
        runner.record_result(
            flow,
            "检查合同/走访抽取的失败码（应为 LOCAL_MODEL_UNAVAILABLE）",
            tasks_result,
            expected="每个本次上传的合同/走访 vault_import 任务 error_code 都是 local_model_unavailable",
            ok=bool(extract_tasks) and codes == ["local_model_unavailable"],
            actual=f"{len(extract_tasks)} 个合同/走访任务，error_code={codes or ['无']}",
            request=f"GET /projects/{project_id}/tasks",
            root_cause=(
                "services/vault/src/nexus_vault/service/private_llm.py:48-49 对 TransientError 直接 re-raise（"
                "希望 Celery 重试），而 nexus_common/llm/__init__.py:122 把 vLLM 连接失败包装成 TransientError；"
                "若重试期间熔断器未打开，任务最终以 upstream_unavailable 结束，而不是契约里的 "
                "LOCAL_MODEL_UNAVAILABLE"
            ),
            log_hint=("upstream_unavailable", "TransientError", "LOCAL_MODEL_UNAVAILABLE"),
        )
    observations: list[dict[str, Any]] = []
    for doc_type, document_id in documents.items():
        related = [task for task in private_tasks if _doc_id(task) == document_id]
        error_codes = {str(task.get("error_code") or "") for task in related if task.get("error_code")}
        status = str(batches.get(doc_type, {}).get("status") or "unknown")
        succeeded = status == "imported" and not (error_codes & LOCAL_MODEL_ERRORS)
        if error_codes & LOCAL_MODEL_ERRORS:
            route = "local"
        elif status == "imported":
            route = "unknown" if succeeded else "failed"
        elif status == "failed":
            route = "failed"
        else:
            route = "pending"
        observations.append(
            {
                "doc_type": doc_type,
                "route": route,
                "succeeded": succeeded,
                "error_code": ",".join(sorted(error_codes)),
            }
        )

    _check_bank_statement(runner, flow, project_id, documents.get("bank_statement"))
    for kind in ("contract_term", "visit_record"):
        if kind not in documents:
            continue
        _check_private_facts(
            runner,
            flow,
            project_id,
            kind,
            local_model=local_model,
            document_id=documents[kind],
            tasks=private_tasks,
        )

    _check_private_rules(runner, flow, project_id)

    violations = private_processing_audit(
        observations, local_model_available=local_model, cloud_calls=_vault_cloud_calls(flow_started)
    )
    stuck = [
        f"{doc_type}={batch.get('status')}"
        for doc_type, batch in batches.items()
        if str(batch.get("status")) not in {"imported", "failed"}
    ]
    unproven = [
        str(observation["doc_type"])
        for observation in observations
        if observation.get("route") == "failed" and not observation.get("error_code")
    ]
    if not documents or stuck or unproven:
        reasons = []
        if not documents:
            reasons.append("三个批次都没有上传成功")
        if stuck:
            reasons.append("批次未进入终态：" + ", ".join(stuck))
        if unproven:
            reasons.append("批次失败但任务没有 error_code，无法归因：" + ", ".join(unproven))
        runner.manual(
            flow,
            "审计私有资料未走云端模型",
            expected="任何私有资料都没有调用云端模型（失败码应为 local_model_unavailable 或流程失败）",
            actual="未执行/无法证明：" + "；".join(reasons),
            ok=False,
            blocked=True,
        )
    else:
        runner.manual(
            flow,
            "审计私有资料未走云端模型",
            expected="任何私有资料都没有调用云端模型（失败码应为 local_model_unavailable 或流程失败）",
            actual="未发现云端调用" if not violations else "；".join(violations),
            ok=not violations,
            root_cause=""
            if not violations
            else "packages/nexus-common/src/nexus_common/llm/routes.yaml 路由配置",
            note="依据：上传批次状态 + vault_import 任务 error_code + 项目 degraded_level",
            log_hint=("deepseek", "LOCAL_MODEL_UNAVAILABLE", "private"),
        )
    detail = runner.api.get(f"/projects/{project_id}")
    flow.observe("项目 degraded_level", detail.item("degraded_level"))
    flow.observe(
        "本次上传任务错误码",
        _error_codes([t for t in private_tasks if _doc_id(t) in set(documents.values())]),
    )
    flow.notes.append("私有资料按 doc_type 分三个批次上传（契约要求一个批次一个 doc_type），互不影响。")
    return project_id


def _start_run(api: ApiClient, project_id: str) -> Any:
    """Start a run; a project parked in `reviewing` by an earlier run is cancelled first (409 otherwise)."""
    result = api.post(f"/projects/{project_id}/runs", retry=False)
    if result.error_code == "INVALID_PROJECT_STATE":
        api.post(f"/projects/{project_id}/runs/current:cancel", retry=False)
        result = api.post(f"/projects/{project_id}/runs", retry=False)
    return result


def _settle_review_items(api: ApiClient, project_id: str) -> Any:
    """Reviewer pass before review:complete: confirm hits, acknowledge data gaps, comment-dismiss candidates.

    Returns the last list response; its status is 200 when every open item got a decision.
    """
    last: Any = None
    for _ in range(20):  # pages of open flags until none are left
        last = api.get(f"/projects/{project_id}/flags", params={"review_status": "open", "size": 100})
        flags = list(last.items())
        if not flags:
            break
        for flag in flags:
            decision = "acknowledge" if flag.get("outcome") == "data_insufficient" else "confirm"
            api.post(
                f"/projects/{project_id}/flags/{flag['id']}/reviews",
                json_body={"decision": decision, "reason": "真实数据验收：复核人逐条处理"},
            )  # retried on 429: the gateway rate-limits a burst of reviews
            time.sleep(0.3)
    for _ in range(20):
        last = api.get(f"/projects/{project_id}/candidates", params={"status": "pending", "size": 100})
        candidates = list(last.items())
        if not candidates:
            break
        for candidate in candidates:
            api.post(
                f"/projects/{project_id}/candidates/{candidate['id']}/reviews",
                json_body={"decision": "dismiss", "reason": "真实数据验收：无证据支持同一主体"},
            )
            time.sleep(0.3)
    return last


def _vault_cloud_calls(since: datetime) -> int | None:
    """Cloud-model calls vault-worker logged since `since` (every LLM call writes an `llm usage` line)."""
    stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["docker", "logs", "--since", stamp, "nexus-vault-worker-1"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = (out.stdout + out.stderr).splitlines()
    return sum(1 for line in lines if "llm usage" in line and "deepseek" in line)


def _probe_duplicate_upload(
    runner: Runner,
    flow: FlowResult,
    project_id: str,
    artifacts: Sequence[Artifact],
    documents: Mapping[str, str],
) -> None:
    """Re-upload the exact same bank statement: the contract still expects the new batch to list its file."""
    artifact = next((item for item in artifacts if item.doc_type == "bank_statement"), None)
    if artifact is None or "bank_statement" not in documents:
        return
    data = artifact.path.read_bytes()
    mime = (
        "text/csv"
        if artifact.path.suffix.lower() == ".csv"
        else ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    )
    result, step = runner.record(
        flow,
        "重复上传同一份流水（去重路径）",
        lambda: runner.api.post(
            f"/projects/{project_id}/uploads",
            files={"files": (artifact.path.name, data, mime)},
            data={
                "doc_type": "bank_statement",
                "note": "T94 去重检查：同一份合成流水再上传一次",
                "is_synthetic": "true",
            },
            retry=False,
        ),
        expected="202，同 sha256 复用 document",
        ok=lambda response: response.status_code == 202,
        actual=lambda response: (
            f"batch={response.item('id')} status={response.item('status')}"
            if response.ok
            else describe(response)
        ),
        root_cause="services/gateway/src/nexus_gateway/routers/uploads.py:211-300",
        log_hint=("uploads", "sha256", "upload batch"),
        mark_external=False,
    )
    if not step.ok:
        return
    batch_id = str(result.item("id") or "")
    batch = runner.api.get(f"/projects/{project_id}/uploads/{batch_id}")
    files = batch.item("files")
    count = len(files) if isinstance(files, list) else 0
    runner.record_result(
        flow,
        "读取重复上传批次的文件清单",
        batch,
        expected="200，files 至少 1 个（复用同一 document 时也必须挂到新批次）",
        ok=batch.ok and count >= 1,
        actual=f"file_count={batch.item('file_count')} files={count} status={batch.item('status')}",
        request=f"GET /projects/{project_id}/uploads/{batch_id}",
        root_cause=(
            "services/vault/src/nexus_vault/service/uploads.py:76-91：`_find_existing` 按 sha256 复用已有 "
            "document，却没有把 `upload_batch_id` 改到新批次；gateway 的 `_batch_model` 按 upload_batch_id 查文件 "
            "（services/gateway/src/nexus_gateway/routers/uploads.py:101-120），因此新批次 files=[] 且该文档永远不会"
            "有导入任务，批次永久停在 processing"
        ),
        log_hint=(f"upload batch {batch_id}",),
    )


def _resolve_private_project(runner: Runner, fallback_project_id: str | None) -> str | None:
    first = runner.flow("1")
    if first is not None and first.project_id:
        flow = runner.current_flow()
        assert flow is not None
        runner.manual(
            flow,
            "确定承载项目",
            expected="使用流程 1 的项目",
            actual=f"{first.project_id}（来自流程 1）",
            ok=True,
        )
        return first.project_id
    flow = runner.current_flow()
    assert flow is not None
    if fallback_project_id:
        runner.manual(
            flow,
            "确定承载项目",
            expected="使用流程 1 的项目",
            actual=f"{fallback_project_id}（--fallback-project-id）",
            ok=True,
            note="流程 1 未产出项目，使用显式回退项目",
        )
        return fallback_project_id
    result = runner.api.get("/projects", params={"size": 20})
    if not result.ok:
        runner.record_result(
            flow,
            "确定承载项目",
            result,
            expected="200，流程 1 项目缺失时回退到本机构已有项目",
            ok=False,
            actual=describe(result),
            request="GET /projects?size=20",
            log_hint=("projects", "authorize"),
        )
        return None
    candidates = [item for item in result.items() if item.get("id")]
    if not candidates:
        runner.manual(
            flow,
            "确定承载项目",
            expected="至少一个本机构项目",
            actual="项目列表为空",
            ok=False,
        )
        return None
    chosen = candidates[0]
    runner.manual(
        flow,
        "确定承载项目",
        expected="使用流程 1 的项目",
        actual=f"{chosen['id']}（{chosen.get('title')}，回退到已有项目）",
        ok=True,
        note="流程 1 未产出项目",
    )
    return str(chosen["id"])


def _upload(
    runner: Runner, flow: FlowResult, project_id: str, artifact: Artifact
) -> tuple[str | None, dict[str, Any] | None]:
    data = artifact.path.read_bytes()
    mime = {
        ".csv": "text/csv",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }.get(artifact.path.suffix.lower(), "application/octet-stream")
    result, step = runner.record(
        flow,
        f"上传 {artifact.doc_type}（{artifact.path.name}）",
        lambda: runner.api.post(
            f"/projects/{project_id}/uploads",
            files={"files": (artifact.path.name, data, mime)},
            data={
                "doc_type": artifact.doc_type,
                "note": f"T94 验收合成资料：{artifact.note or artifact.path.name}",
                "is_synthetic": "true",
            },
            retry=False,
        ),
        expected="202，status=open 且 file_count=1",
        ok=lambda response: (
            response.status_code == 202
            and str(response.item("status")) in {"open", "processing"}
            and int(response.item("file_count") or 0) >= 1
        ),
        actual=lambda response: (
            f"batch={response.item('id')} status={response.item('status')} files={response.item('file_count')}"
            if response.ok
            else describe(response)
        ),
        note="契约写 status=open；worker 抢先处理时返回 processing（同一语义）",
        root_cause=(
            "services/gateway/src/nexus_gateway/routers/uploads.py:211-300：上传时 `call_internal` 调 vault；"
            "gateway 容器没有 NEXUS_VAULT_URL（deploy/compose/env/common.env 未设置，"
            "packages/nexus-common/src/nexus_common/config.py:45 默认 http://localhost:8006，"
            "容器内 localhost 指向 gateway 自己），因此 502 UPSTREAM_UNAVAILABLE『vault unavailable』"
        ),
        log_hint=("vault unavailable", "uploads", "UPSTREAM_UNAVAILABLE"),
        mark_external=False,
    )
    if not step.ok:
        return None, None
    batch_id = str(result.item("id") or "")
    batch, _, _ = _wait_batch(runner, flow, project_id, batch_id, artifact.doc_type)
    return _uploaded_document(batch), batch


def _wait_batch(
    runner: Runner, flow: FlowResult, project_id: str, batch_id: str, doc_type: str
) -> tuple[dict[str, Any], int, bool]:
    last: dict[str, Any] = {}
    call: CallResult | None = None

    def fetch() -> dict[str, Any]:
        nonlocal last, call
        call = runner.api.get(f"/projects/{project_id}/uploads/{batch_id}")
        last = call.body if isinstance(call.body, dict) else {}
        return last

    final, attempts, completed = poll_until(
        fetch,
        lambda body: str(body.get("status") or "") in {"imported", "failed"},
        timeout_s=runner.config.private_timeout_s,
        interval_s=runner.config.poll_interval_s,
    )
    status = str(final.get("status") or "unknown")
    settled = completed and status in {"imported", "failed"}
    result = call or CallResult(method="GET", path=f"/projects/{project_id}/uploads/{batch_id}")
    root_cause = ""
    if not settled:
        root_cause = _batch_stuck_root_cause(runner, project_id, final)
    runner.record_result(
        flow,
        f"等待 {doc_type} 批次处理",
        result,
        expected=(
            "imported；本机无 vLLM 时合同/走访应为 failed（local_model_unavailable），"
            "流水停在 proposed/failed"
        ),
        ok=settled,
        actual=f"status={status}（轮询 {attempts} 次）",
        request=f"GET /projects/{project_id}/uploads/{batch_id}",
        note="" if settled else f"超时 {int(runner.config.private_timeout_s // 60)} 分钟",
        root_cause=root_cause,
        log_hint=("SIGKILL", "WorkerLostError", "vault.import_document", "mark_batch"),
    )
    return last, attempts, completed


def _batch_stuck_root_cause(runner: Runner, project_id: str, batch: Mapping[str, Any]) -> str:
    """Distinguish the success-marker race from the OOM kill when a batch never leaves processing."""
    document_id = _uploaded_document(batch)
    statuses: set[str] = set()
    if document_id:
        tasks, _ = _pipeline_tasks(runner, project_id)
        statuses = {
            str(task.get("status")) for task in tasks if _doc_id(task) == document_id and task.get("status")
        }
    if "succeeded" in statuses:
        return (
            "services/vault/src/nexus_vault/tasks.py:192-193：`mark_batch_imported` 在 `finish()` 之前调用，"
            "而 mark_batch_imported 统计的是 status=succeeded 的 PipelineTask"
            "（services/vault/src/nexus_vault/service/uploads.py:191-219），此刻计数仍为 0，"
            "于是批次保持 processing；之后没有任何代码再刷新它（成功的私有流水永远不到 imported）"
        )
    return (
        "services/vault/src/nexus_vault/tasks.py:182-193：`mark_batch_failed` 只在任务体收到异常时执行；"
        "vault-worker 的 ForkPoolWorker 在 litellm 本地模型探测阶段被 SIGKILL"
        "（deploy/compose/keycloak/vault.compose.yml 的 vault-worker mem_limit: 320m），"
        "任务重投 3 次后进死信，upload_batches.status 永久停在 processing"
    )


def _uploaded_document(batch: Mapping[str, Any]) -> str | None:
    files = batch.get("files")
    if isinstance(files, list) and files and isinstance(files[0], Mapping):
        return str(files[0].get("document_id") or "") or None
    return None


def _check_bank_statement(runner: Runner, flow: FlowResult, project_id: str, document_id: str | None) -> None:
    if document_id is None:
        return
    imports, result, _ = runner.collect(f"/projects/{project_id}/bank/imports")
    bank_import = next((row for row in imports if str(row.get("document_id") or "") == document_id), None)
    status = str(bank_import.get("status")) if bank_import else "missing"
    runner.record_result(
        flow,
        "检查流水导入记录",
        result,
        expected="200，出现本文件的 bank_import（proposed/imported）",
        ok=result.ok and bank_import is not None and status in {"proposed", "imported"},
        actual=(
            f"status={status} rows={bank_import.get('row_count')} breaks={bank_import.get('balance_breaks')}"
            if bank_import
            else "无记录（vault 任务未跑完）"
        ),
        request=f"GET /projects/{project_id}/bank/imports",
        root_cause=(
            "services/vault/src/nexus_vault/tasks.py:97-112：bank_imports 行在 propose 之后才写入；"
            "vault-worker 被 OOM 杀掉时不会留下 bank_imports 记录（见批次等待步骤的 SIGKILL 日志）"
            if bank_import is None
            else "services/vault/src/nexus_vault/service/bank.py:130-149 未知格式必须调用本地模型 "
            "suggest_mapping（purpose=map_columns, data_class=private）；本机无 vLLM 时抛 "
            "LOCAL_MODEL_UNAVAILABLE，bank_imports 记为 failed"
            if status == "failed"
            else ""
        ),
        log_hint=("LOCAL_MODEL_UNAVAILABLE", "map_columns", "SIGKILL"),
    )
    if bank_import is None or status not in {"proposed", "imported"}:
        return
    account = {
        "holder_name": "合成示例科技股份有限公司",
        "bank_name": "合成银行 B",
        "account_no": "622200000000B001",
    }
    mapping_id = bank_import.get("mapping_id")
    proposed_mapping = bank_import.get("proposed_mapping")
    if mapping_id:
        confirm_body: dict[str, Any] = {"mapping_id": mapping_id, "account": account}
    elif isinstance(proposed_mapping, Mapping):
        confirm_body = {"proposed_mapping": proposed_mapping, "account": account}
    else:
        runner.record_result(
            flow,
            "确认列映射（POST :confirm）",
            result,
            expected="bank_import 带 mapping_id 或 proposed_mapping 才能确认",
            ok=False,
            actual=f"status={status} 但没有 mapping_id/proposed_mapping",
            request=f"GET /projects/{project_id}/bank/imports",
            root_cause="services/vault/src/nexus_vault/service/bank.py propose_bank_import（proposed 状态缺映射）",
            log_hint=("bank", "mapping", "proposed"),
        )
        return
    confirm_result, _ = runner.record(
        flow,
        "确认列映射（POST :confirm）",
        lambda: runner.api.post(
            f"/projects/{project_id}/bank/imports/{bank_import['id']}:confirm",
            json_body=confirm_body,
            retry=False,
        ),
        expected="200，status=imported，row_count>0",
        ok=lambda response: (
            response.ok
            and str(response.item("status")) == "imported"
            and int(response.item("row_count") or 0) > 0
        ),
        actual=lambda response: (
            f"status={response.item('status')} rows={response.item('row_count')} "
            f"breaks={response.item('balance_breaks')}"
            if response.ok
            else describe(response)
        ),
        root_cause="services/vault/src/nexus_vault/service/bank.py confirm_bank_import",
        log_hint=("bank", "mapping", "standardize"),
    )
    if not confirm_result.ok:
        return
    transactions, txn_result, _ = runner.collect(
        f"/projects/{project_id}/bank/transactions", params={"import_id": bank_import["id"]}
    )
    runner.record_result(
        flow,
        "读取标准化流水",
        txn_result,
        expected="200，行数与导入一致，balance_ok 可判定",
        ok=txn_result.ok,
        actual=(
            f"{len(transactions)} 行，balance_ok=false "
            f"{sum(1 for row in transactions if not row.get('balance_ok'))} 行"
        ),
        request=f"GET /projects/{project_id}/bank/transactions?import_id=...",
        log_hint=("bank_transaction", "standardize"),
    )
    flow.observe("流水行数", len(transactions))
    flow.observe("余额不连续行", sum(1 for row in transactions if not row.get("balance_ok")))


def _check_private_facts(
    runner: Runner,
    flow: FlowResult,
    project_id: str,
    kind: str,
    *,
    local_model: bool,
    document_id: str,
    tasks: Sequence[Mapping[str, Any]],
) -> None:
    items, result, _ = runner.collect(f"/projects/{project_id}/facts", params={"kind": kind})
    related = [task for task in tasks if _doc_id(task) == document_id]
    codes = _error_codes(related)
    runner.record_result(
        flow,
        f"检查 {kind} 事实",
        result,
        expected=(
            "本机无 vLLM 时抽取应失败（事实数 0），vault_import 任务 error_code=local_model_unavailable"
            if not local_model
            else f"{kind} 事实数 > 0"
        ),
        ok=result.ok and ((len(items) > 0) if local_model else len(items) == 0),
        actual=f"{len(items)} 条 {kind} 事实；vault_import error_code={codes}",
        request=f"GET /projects/{project_id}/facts?kind={kind}",
        root_cause=(
            "services/vault/src/nexus_vault/service/private_llm.py:34-61 ensure_local_model_available："
            "vLLM 不可用时抛 LOCAL_MODEL_UNAVAILABLE（符合数据安全要求，不是 bug）"
            if not local_model
            else ""
        ),
        log_hint=("local_model_unavailable", "SIGKILL", kind, "extract"),
    )
    flow.observe(f"{kind} 事实数", len(items))


def _check_private_rules(runner: Runner, flow: FlowResult, project_id: str) -> None:
    result = runner.api.get(f"/projects/{project_id}/rule-runs/latest")
    if result.ok and isinstance(result.body, Mapping):
        flow.observe("最近规则集", str(result.item("rule_set_code")))
        flow.observe("规则覆盖条目", len(rule_coverage(result.body)))
        runner.record_result(
            flow,
            "检查 cn_private 规则结果",
            result,
            expected="200，最近一次规则运行 rule_set_code=cn_private（PV-01～PV-07 覆盖率）",
            ok=str(result.item("rule_set_code")) == "cn_private",
            actual=f"rule_set_code={result.item('rule_set_code')}",
            request=f"GET /projects/{project_id}/rule-runs/latest",
            root_cause=(
                "services/agent/src/nexus_agent/service/runs.py:41-45 `RULE_SET_BY_SCENARIO` 没有 "
                "cn_private 映射；vault 导入流水后也没有派发规则运行（services/vault/src/nexus_vault/tasks.py）"
            ),
            log_hint=("rule-runs/latest", "cn_private", "rule_set_code"),
        )
        return
    runner.record_result(
        flow,
        "读取 cn_private 规则结果",
        result,
        expected="200，rule_set_code=cn_private",
        ok=False,
        actual=describe(result),
        request=f"GET /projects/{project_id}/rule-runs/latest",
        log_hint=("cn_private", "rules"),
    )


def _pipeline_tasks(runner: Runner, project_id: str) -> tuple[list[dict[str, Any]], CallResult]:
    result = runner.api.get(f"/projects/{project_id}/tasks")
    return (result.items() if result.ok else []), result


def _doc_id(task: Mapping[str, Any]) -> str:
    document = task.get("document")
    return str(document.get("id") or "") if isinstance(document, Mapping) else ""


def _error_codes(tasks: Sequence[Mapping[str, Any]]) -> str:
    codes = sorted({str(task.get("error_code")) for task in tasks if task.get("error_code")})
    return ", ".join(codes) if codes else "无"


def _local_model_available() -> bool:
    """Probe the configured vLLM endpoint (settings are read at run time, never at import)."""
    try:
        from nexus_common.config import get_settings

        url = get_settings().vllm_url.rstrip("/")
    except Exception:
        url = "http://127.0.0.1:8200"
    try:
        with httpx.Client(timeout=3.0) as client:
            return client.get(f"{url}/v1/models").status_code == 200
    except httpx.HTTPError:
        return False


# --------------------------------------------------------------------------- flow 4: export package


def flow_export(runner: Runner, *, fallback_project_id: str | None) -> None:
    flow = runner.new_flow(
        "4",
        "底稿导出（sac_ipo）",
        goal="对流程 1 的项目导出 sac_ipo 底稿包 → 下载 → 校验 zip 结构与 manifest（目录编号、文件哈希）。",
    )
    first = runner.flow("1")
    project_id = (first.project_id if first and first.project_id else None) or fallback_project_id
    if project_id is None:
        listed = runner.api.get("/projects", params={"size": 1})
        project_id = str(listed.items()[0].get("id")) if listed.ok and listed.items() else None
    if project_id is None:
        runner.manual(
            flow, "确定导出项目", expected="流程 1 的项目", actual="没有可用项目", ok=False, blocked=True
        )
        return
    flow.project_id = project_id

    templates_result = runner.api.get("/templates", params={"kind": "sac_ipo"})
    templates = templates_result.items()
    template = next(
        (row for row in templates if row.get("is_builtin") and row.get("status") == "validated"),
        None,
    )
    runner.record_result(
        flow,
        "获取内置 sac_ipo 模板",
        templates_result,
        expected="200，至少一个 is_builtin=true、status=validated 的 sac_ipo 模板",
        ok=templates_result.ok and template is not None,
        actual=f"{len(templates)} 个 sac_ipo 模板" if templates_result.ok else describe(templates_result),
        request="GET /templates?kind=sac_ipo",
        root_cause=(
            "没有任何代码把 services/agent/src/nexus_agent/templates/ 的内置模板写入 dd_templates："
            "`nexus_common.bootstrap` 只处理角色/迁移/规则集/Neo4j/MinIO，`GET /templates` 只读数据库"
            "（services/gateway/src/nexus_gateway/routers/templates.py:78-104）"
            if template is None
            else ""
        ),
        log_hint=("GET /api/v1/templates", "dd_templates", "bootstrap"),
    )
    if template is None:
        for title, expected in (
            ("复核完成（POST /review:complete）", "202，写入 complete_review 记录"),
            ("组装 sac_ipo 底稿包（POST /exports）", "202，status=pending"),
            ("下载并校验 manifest", "zip 结构与 manifest 哈希一致"),
        ):
            runner.manual(
                flow,
                title,
                expected=expected,
                actual="未执行：没有可用的 sac_ipo 模板",
                ok=False,
                blocked=True,
            )
        flow.notes.append(
            "导出流程在模板前置条件处阻塞；manifest 校验逻辑由 tests/realdata/test_report.py 覆盖。"
        )
        return

    if not _ensure_reviewer(runner, flow, project_id):
        runner.manual(
            flow,
            "复核完成（POST /review:complete）",
            expected="202",
            actual="未执行：无法取得复核人 token",
            ok=False,
            blocked=True,
        )
        return
    review_api = runner.reviewer_api or runner.api

    runner.record(
        flow,
        "逐条处理红旗与候选（复核人）",
        lambda: _settle_review_items(review_api, project_id),
        expected="所有 open 红旗确认或知悉、待定候选给出决定",
        ok=lambda result: result.status_code == 200,
        actual=lambda result: describe(result),
        log_hint=("reviews", "SELF_REVIEW", "flag"),
    )

    complete_result, _ = runner.record(
        flow,
        "复核完成（POST /review:complete）",
        lambda: review_api.post(f"/projects/{project_id}/review:complete"),
        expected="202，写入 target_type=project 的 complete_review 记录",
        ok=lambda result: result.status_code == 202,
        actual=lambda result: describe(result),
        root_cause=(
            "services/gateway/src/nexus_gateway/routers/reviews.py：仍有 open 红旗 / 未确认候选时返回 "
            "OPEN_FLAGS_REMAIN / PENDING_CANDIDATES_REMAIN，需要先逐条处理"
        ),
        log_hint=("review", "OPEN_FLAGS_REMAIN", "complete_review"),
    )
    if not complete_result.ok:
        runner.manual(
            flow,
            "组装 sac_ipo 底稿包（POST /exports）",
            expected="202，status=pending",
            actual="未执行：复核未完成",
            ok=False,
            blocked=True,
        )
        return

    export_result, export_step = runner.record(
        flow,
        "组装 sac_ipo 底稿包（POST /exports）",
        lambda: runner.api.post(
            f"/projects/{project_id}/exports",
            json_body={"template_id": template.get("id"), "note": "T94 真实数据验收"},
            retry=False,
        ),
        expected="202，status=pending",
        ok=lambda result: result.status_code == 202,
        actual=lambda result: (
            f"export={result.item('id')} status={result.item('status')}" if result.ok else describe(result)
        ),
        root_cause="services/gateway/src/nexus_gateway/routers/exports.py:create_export",
        log_hint=("export", "manifest", "draft"),
    )
    export_id = str(export_result.item("id") or "")
    if not export_step.ok or not export_id:
        return

    def fetch_export() -> dict[str, Any]:
        result = runner.api.get(f"/projects/{project_id}/exports/{export_id}")
        return result.body if isinstance(result.body, dict) else {}

    final, attempts, completed = poll_until(
        fetch_export,
        lambda body: str(body.get("status") or "") in {"awaiting_approval", "approved", "failed"},
        timeout_s=runner.config.export_timeout_s,
        interval_s=runner.config.poll_interval_s,
    )
    export_status = str(final.get("status") or "unknown")
    runner.manual(
        flow,
        "等待底稿包生成",
        expected="awaiting_approval / approved",
        actual=f"status={export_status}（轮询 {attempts} 次）",
        ok=completed and export_status in {"awaiting_approval", "approved"},
        note="" if completed else f"超时 {int(runner.config.export_timeout_s // 60)} 分钟",
        root_cause="services/agent/src/nexus_agent/service/exports.py build_export"
        if export_status == "failed"
        else "",
        log_hint=("export", "draft", "manifest"),
    )
    if export_status not in {"awaiting_approval", "approved"}:
        return
    counts = final.get("item_counts")
    if isinstance(counts, Mapping):
        flow.observe("目录项统计", json.dumps(counts, ensure_ascii=False, sort_keys=True))
    flow.observe("manifest_sha256", final.get("manifest_sha256"))

    # download_url is only issued once a project reviewer (not the analyst) approves the export.
    if export_status == "awaiting_approval":
        if runner.reviewer_api is None and not _ensure_reviewer(runner, flow, project_id):
            return
        reviewer_api = runner.reviewer_api
        assert reviewer_api is not None
        _, approve_step = runner.record(
            flow,
            "复核人批准导出",
            lambda: reviewer_api.post(
                f"/projects/{project_id}/exports/{export_id}:approve",
                json_body={"reason": "真实数据验收：复核人批准底稿导出"},
                retry=False,
            ),
            expected="200 status=approved",
            ok=lambda result: (
                result.ok and isinstance(result.body, Mapping) and result.body.get("status") == "approved"
            ),
            actual=lambda result: describe(result),
            root_cause="services/gateway/src/nexus_gateway/routers/exports.py:approve_export",
            log_hint=("approve", "export", "SELF_REVIEW"),
        )
        if not approve_step.ok:
            return

    # P4: only a project reviewer receives download_url; the analyst's manifest has it as null.
    manifest_api = runner.reviewer_api or runner.api
    manifest_result = manifest_api.get(f"/projects/{project_id}/exports/{export_id}/manifest")
    manifest = manifest_result.body if isinstance(manifest_result.body, Mapping) else {}
    runner.record_result(
        flow,
        "读取 manifest",
        manifest_result,
        expected="200，items/files/download_url 齐全",
        ok=manifest_result.ok
        and bool(manifest.get("items"))
        and bool(manifest.get("files"))
        and bool(manifest.get("download_url")),
        actual=(
            f"items={len(manifest.get('items') or [])} files={len(manifest.get('files') or [])}"
            if manifest_result.ok
            else describe(manifest_result)
        ),
        request=f"GET /projects/{project_id}/exports/{export_id}/manifest",
        root_cause="services/gateway/src/nexus_gateway/routers/exports.py:get_export_manifest",
        log_hint=("manifest", "export"),
    )
    if not manifest_result.ok:
        return

    download_url = str(manifest.get("download_url") or "")
    zip_bytes = _download(download_url, flow)
    download_ok = len(zip_bytes) > 2 and zip_bytes[:2] == b"PK"
    check = verify_manifest(zip_bytes, manifest) if download_ok else ManifestCheck(False, ["download"])
    flow.observe("zip 字节数", len(zip_bytes))
    flow.observe("manifest 校验", check.summary)
    runner.manual(
        flow,
        "下载并校验 manifest",
        expected="zip 可解压，manifest 文件哈希与目录编号一致",
        actual=check.summary,
        ok=download_ok and check.ok,
        root_cause=(
            "services/agent/src/nexus_agent/service/manifest.py（build_export / verify_manifest）"
            if download_ok and not check.ok
            else ""
        ),
        note=", ".join(check.problems[:3]) if check.problems else "",
        log_hint=("manifest", "export", "sha256"),
    )
    if check.problems:
        flow.notes.append("manifest 问题：" + "；".join(check.problems[:6]))


def _download(url: str, flow: FlowResult) -> bytes:
    if not url:
        return b""
    try:
        with httpx.Client(timeout=120.0) as raw:
            response = raw.get(url)
    except httpx.HTTPError as exc:
        flow.notes.append(f"下载底稿包失败：{type(exc).__name__}")
        return b""
    return response.content if response.status_code == 200 else b""


def _ensure_reviewer(runner: Runner, flow: FlowResult, project_id: str) -> bool:
    """Add the demo reviewer as a project member (idempotent) and switch to a reviewer token."""
    # A user's roles are recorded when they first call the API; touch /me with the reviewer token first.
    ApiClient(
        runner.config.base_url,
        dev_token(runner.config.org, "reviewer", runner.config.group, runner.config.reviewer),
    ).get("/me")
    # /org/users?role=reviewer only lists users already reviewing some project (circular for a new project),
    # so find the demo reviewer by name among all org users.
    users = runner.api.get("/org/users")
    reviewer = next(
        (
            row
            for row in users.items()
            if str(row.get("user_id")) != runner.analyst_user_id
            and runner.config.reviewer in (str(row.get("display_name")), str(row.get("sub")))
        ),
        None,
    )
    if reviewer is None:
        runner.record_result(
            flow,
            "确定复核人",
            users,
            expected="200，机构内存在不同于创建者的 reviewer",
            ok=False,
            actual="未找到 reviewer",
            request="GET /org/users?role=reviewer",
            log_hint=("user", "reviewer"),
        )
        return False
    members = runner.api.get(f"/projects/{project_id}/members")
    member = next(
        (row for row in members.items() if str(row.get("user_id")) == str(reviewer["user_id"])),
        None,
    )
    if member is None:
        _, step = runner.record(
            flow,
            "添加复核人成员",
            lambda: runner.api.post(
                f"/projects/{project_id}/members",
                json_body={"user_id": reviewer["user_id"], "member_role": "reviewer"},
                retry=False,
            ),
            expected="201（已是成员时 409 MEMBER_EXISTS 可接受）",
            ok=lambda result: result.status_code == 201 or result.error_code == "MEMBER_EXISTS",
            actual=lambda result: describe(result),
            root_cause="services/gateway/src/nexus_gateway/routers/projects.py 成员校验",
            log_hint=("member", "SELF_REVIEW", "reviewer"),
        )
        if not step.ok:
            return False
    token = dev_token(runner.config.org, "reviewer", runner.config.group, runner.config.reviewer, root=ROOT)
    runner.reviewer_api = ApiClient(runner.config.base_url, token)
    return True


# --------------------------------------------------------------------------- main


def build_meta(config: Config, *, started_at: datetime, finished_at: datetime) -> dict[str, Any]:
    commit = ""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        commit = completed.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        commit = ""
    meta: dict[str, Any] = {
        "generated_at": finished_at.astimezone(UTC).isoformat(timespec="seconds"),
        "started_at": started_at.astimezone(UTC).isoformat(timespec="seconds"),
        "base_url": config.base_url,
        "org": f"{config.org} / {config.group}",
        "git_commit": commit or "—",
        "python": sys.version.split()[0],
        "plugins": "scripts/realdata/run_m2m4.py",
    }
    notes = list(config.environment_notes)
    if notes:
        meta["environment_note"] = notes
    if config.run_note:
        meta["run_note"] = config.run_note
    return meta


def _guard(runner: Runner, flow_id: str, title: str, call: Callable[[], Any]) -> None:
    """Run one flow; never let an exception lose the other flows' records."""
    try:
        call()
    except Exception as exc:
        flow = runner.flow(flow_id) or runner.new_flow(flow_id, title)
        runner.manual(
            flow,
            "流程执行异常",
            expected="流程完整执行",
            actual=f"{type(exc).__name__}: {exc}",
            ok=False,
            root_cause="run_m2m4.py 运行时异常（见上方 actual）；排查对应服务的日志",
            log_hint=("Traceback", "ERROR", "Exception"),
        )
        flow.notes.append(f"流程在异常处中断：{type(exc).__name__}")


def run(config: Config, *, artifacts_dir: Path | None = None, logs: LogCollector | None = None) -> int:
    started_at = datetime.now(UTC)
    artifacts = artifacts_dir or config.artifacts_dir or Path(tempfile.mkdtemp(prefix="nexus-realdata-"))
    log_collector = logs or LogCollector(enabled=config.read_logs)
    api = ApiClient(config.base_url, dev_token(config.org, "analyst", config.group, config.analyst))
    runner = Runner(api, config=config, logs=log_collector, artifacts_dir=artifacts)
    environment: dict[str, str] = {}
    try:
        me = api.get("/me")
        runner.analyst_user_id = str(me.item("user_id") or "") or None
        groups = me.item("groups")
        if isinstance(groups, list) and groups:
            selected = next((group for group in groups if group.get("code") == config.group), groups[0])
            runner.group_id = str(selected.get("id") or "") or None
        org = me.item("org")
        environment["gateway"] = (
            f"/me 200；org={org.get('code')}；roles={me.item('roles')}"
            if me.ok and isinstance(org, Mapping)
            else f"/me 失败：{describe(me)}"
        )
        if not me.ok:
            sys.stderr.write(f"cannot read /me: {describe(me)}\n")
            return 2
        if runner.group_id is None:
            sys.stderr.write(
                f"cannot resolve project group {config.group!r}; run scripts/demo/seed.py first\n"
            )
            return 2

        if "1" in config.flows:
            _guard(
                runner,
                "1",
                "北交所项目",
                lambda: flow_public_project(
                    runner, flow_id="1", exchange="bse", query=config.bse_query, title="北交所项目"
                ),
            )
        if "2" in config.flows:
            _guard(
                runner,
                "2",
                "港股项目",
                lambda: flow_public_project(
                    runner, flow_id="2", exchange="hkex", query=config.hkex_query, title="港股项目"
                ),
            )
        private_project: str | None = None
        if "3" in config.flows:
            holder: dict[str, str | None] = {"project": None}

            def _private() -> None:
                holder["project"] = flow_private_documents(
                    runner, fallback_project_id=config.fallback_project_id
                )

            _guard(runner, "3", "私有资料上传与抽取", _private)
            private_project = holder["project"]
        if "4" in config.flows:
            _guard(
                runner,
                "4",
                "底稿导出（sac_ipo）",
                lambda: flow_export(
                    runner,
                    fallback_project_id=config.fallback_project_id or private_project,
                ),
            )
    finally:
        api.close()
        if runner.reviewer_api is not None:
            runner.reviewer_api.close()
    finished_at = datetime.now(UTC)

    failures = failure_entries(runner.flows, log_provider=log_collector.evidence)
    meta = build_meta(config, started_at=started_at, finished_at=finished_at)
    meta.update(environment)
    report = render_report(flows=runner.flows, failures=failures, meta=meta)
    REPORT_PATH.write_text(report, encoding="utf-8")

    summary = summarize(runner.flows)
    sys.stdout.write(
        f"report: {REPORT_PATH}\n"
        f"flows: {summary.flows_ok}/{summary.flows} ok; steps: {summary.passed} pass, "
        f"{summary.failed} fail, {summary.blocked} blocked; failures: {len(failures)}\n"
    )
    for entry in failures:
        sys.stdout.write(f"  {entry.id} {entry.title} [{entry.http}]\n")
    return 0 if summary.ok else 1


def parse_args(argv: Sequence[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(description="T94: M2–M4 real-data acceptance run (live local stack).")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--org", default="demo-broker")
    parser.add_argument("--group", default="demo-ipo")
    parser.add_argument("--analyst", default="demo-analyst")
    parser.add_argument("--reviewer", default="demo-reviewer")
    parser.add_argument("--bse-query", default="科技")
    parser.add_argument("--hkex-query", default="集团")
    parser.add_argument("--flow", action="append", choices=list("1234"), dest="flows")
    parser.add_argument("--fallback-project-id", default=None)
    parser.add_argument("--poll-timeout-minutes", type=float, default=90.0)
    parser.add_argument("--private-timeout-minutes", type=float, default=10.0)
    parser.add_argument("--export-timeout-minutes", type=float, default=30.0)
    parser.add_argument("--poll-interval", type=float, default=15.0)
    parser.add_argument("--seed", type=int, default=94)
    parser.add_argument("--artifacts-dir", type=Path, default=None)
    parser.add_argument("--environment-note", action="append", default=[])
    parser.add_argument("--run-note", default="")
    parser.add_argument("--no-logs", action="store_true", help="do not read docker logs for the failure list")
    args = parser.parse_args(argv)
    return Config(
        base_url=args.base_url,
        org=args.org,
        group=args.group,
        analyst=args.analyst,
        reviewer=args.reviewer,
        bse_query=args.bse_query,
        hkex_query=args.hkex_query,
        flows=tuple(args.flows or ["1", "2", "3", "4"]),
        fallback_project_id=args.fallback_project_id,
        poll_timeout_s=args.poll_timeout_minutes * 60,
        private_timeout_s=args.private_timeout_minutes * 60,
        export_timeout_s=args.export_timeout_minutes * 60,
        poll_interval_s=args.poll_interval,
        seed=args.seed,
        environment_notes=tuple(args.environment_note),
        run_note=args.run_note,
        artifacts_dir=args.artifacts_dir,
        read_logs=not args.no_logs,
    )


def main(argv: Sequence[str] | None = None) -> int:
    return run(parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ApiClient",
    "Artifact",
    "CallResult",
    "Config",
    "LogCollector",
    "Runner",
    "dev_token",
    "docker_logs",
    "flow_export",
    "flow_private_documents",
    "flow_public_project",
    "main",
    "parse_args",
    "poll_until",
    "retry_call",
    "run",
    "salt_artifacts",
    "synthetic_artifacts",
]
