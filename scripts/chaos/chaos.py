"""Fault-injection executor for the T92 chaos drills (spec section 17, SC-5).

The scenarios live in ``scripts/chaos/scenarios.yaml``. Every scenario has an injection command, a restore
command, a set of expectations read from the public API and a timeout. Nothing is executed by default: the
executor runs in dry-run mode and prints the exact ``docker compose`` commands it *would* run. Pass
``--no-dry-run`` (plus a project id and a dev token) to execute a drill for real.

Typical use::

    uv run python scripts/chaos/chaos.py                       # dry-run, all scenarios
    uv run python scripts/chaos/chaos.py --scenario neo4j-down --no-dry-run \
        --project-id <uuid> --token "$(make dev-token ...)"

Real runs always restore the dependency in a ``finally`` block, even when an injection command fails, the
API snapshot raises or an expectation is not met. The markdown report is written to
``docs/chaos-report-<date>.md`` unless ``--report`` overrides it.

See ``docs/chaos.md`` for the operator guide, the expected degradation level of every scenario and the
mapping to spec section 17.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCENARIOS = Path(__file__).with_name("scenarios.yaml")
DEFAULT_COMPOSE_REL = "deploy/compose/docker-compose.yml"
DEFAULT_API_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_POLL_INTERVAL_S = 10.0

#: Sentinel for "the snapshot has no such field". Every operator fails on it (a missing field is never a pass).
MISSING = object()

#: Path segment: ``name``, ``name[*]`` or ``name[key=value]``.
_SEGMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\[(\*|[A-Za-z_][A-Za-z0-9_]*=[^\[\]]+)\])?$")

_UNARY_OPS = frozenset({"nonempty", "empty"})
_OPS = frozenset(
    {
        "eq",
        "ne",
        "gte",
        "lte",
        "in",
        "not_in",
        "contains",
        "all_in",
        "any_in",
        "all_eq",
        "count_gte",
        "count_eq",
        "max_gte",
        *_UNARY_OPS,
    }
)
_NUMERIC_OPS = frozenset({"gte", "lte", "count_gte", "count_eq", "max_gte"})
_SEQUENCE_VALUE_OPS = frozenset({"in", "not_in", "all_in", "any_in", "all_eq"})
_LIST_OPS = frozenset({"all_in", "any_in", "all_eq", "count_gte", "count_eq", "max_gte"})


class ChaosError(RuntimeError):
    """A drill could not be executed (bad command, failed docker invocation, API unavailable)."""


class ScenarioError(ValueError):
    """``scenarios.yaml`` is incomplete, inconsistent or references an unknown service."""


class SnapshotError(ChaosError):
    """The public API could not be read while collecting evidence for a scenario."""


@dataclass(frozen=True)
class Expectation:
    """One assertion over an API snapshot: ``path`` (dotted, list-aware), ``op`` and ``value``."""

    path: str
    op: str
    value: Any = None
    description: str = ""


@dataclass(frozen=True)
class Scenario:
    """One fault drill, exactly as written in ``scenarios.yaml``."""

    id: str
    title: str
    spec_ref: str
    services: tuple[str, ...]
    inject: tuple[tuple[str, ...], ...]
    restore: tuple[tuple[str, ...], ...]
    expectations: tuple[Expectation, ...]
    timeout_s: int
    verify_before_restore: bool = True
    notes: str = ""


@dataclass(frozen=True)
class ScenarioFile:
    """The parsed scenario file plus the compose file its service names are validated against."""

    path: Path
    compose_file: Path
    api_base_url: str
    poll_interval_s: float
    scenarios: tuple[Scenario, ...]


@dataclass(frozen=True)
class CheckResult:
    """Result of one expectation over one snapshot."""

    expectation: Expectation
    ok: bool
    actual: Any = None

    @property
    def expected(self) -> str:
        return f"{self.expectation.op} {_format(self.expectation.value)}"


@dataclass(frozen=True)
class ScenarioOutcome:
    """Everything the report needs to know about one executed scenario."""

    scenario: Scenario
    status: str  # "passed" | "failed" | "error"
    checks: tuple[CheckResult, ...] = ()
    snapshot: Mapping[str, Any] | None = None
    error: str | None = None
    restore_error: str | None = None
    restored: bool = False
    duration_s: float = 0.0
    checks_after_restore: bool = False


# --------------------------------------------------------------------------- loader


def load_scenario_file(
    path: Path | str = DEFAULT_SCENARIOS,
    *,
    repo_root: Path | str = REPO_ROOT,
) -> ScenarioFile:
    """Parse and validate a scenario file.

    Validation is the contract of AC1: every scenario carries inject/restore/expectations/timeout, every
    service it names exists in the compose file, every command is a non-empty ``docker`` argv and every
    expectation uses a known operator with a value of the right shape.
    """
    scenario_path = Path(path)
    root = Path(repo_root)
    try:
        raw = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ScenarioError(f"cannot read scenario file {scenario_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ScenarioError(f"invalid YAML in {scenario_path}: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise ScenarioError(f"{scenario_path}: top level must be a mapping")

    version = raw.get("version")
    if version != 1:
        raise ScenarioError(f"{scenario_path}: unsupported version {version!r} (expected 1)")

    compose_rel = str(raw.get("compose_file", DEFAULT_COMPOSE_REL))
    compose_file = (root / compose_rel).resolve()
    compose_services = _compose_services(compose_file)

    api_base_url = str(raw.get("api_base_url", DEFAULT_API_BASE_URL))
    try:
        poll_interval_s = float(raw.get("poll_interval_s", DEFAULT_POLL_INTERVAL_S))
    except (TypeError, ValueError) as exc:
        raise ScenarioError(f"{scenario_path}: poll_interval_s must be a number") from exc
    if poll_interval_s <= 0:
        raise ScenarioError(f"{scenario_path}: poll_interval_s must be > 0")

    entries = raw.get("scenarios")
    if not isinstance(entries, list) or not entries:
        raise ScenarioError(f"{scenario_path}: scenarios must be a non-empty list")

    scenarios: list[Scenario] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        scenario = _parse_scenario(
            entry, index=index, compose_file=compose_file, compose_services=compose_services
        )
        if scenario.id in seen:
            raise ScenarioError(f"{scenario_path}: duplicate scenario id {scenario.id!r}")
        seen.add(scenario.id)
        scenarios.append(scenario)

    return ScenarioFile(
        path=scenario_path,
        compose_file=compose_file,
        api_base_url=api_base_url,
        poll_interval_s=poll_interval_s,
        scenarios=tuple(scenarios),
    )


def _compose_services(compose_file: Path) -> set[str]:
    try:
        compose = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ScenarioError(f"cannot read compose file {compose_file}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ScenarioError(f"invalid YAML in compose file {compose_file}: {exc}") from exc
    services = compose.get("services") if isinstance(compose, Mapping) else None
    if not isinstance(services, Mapping) or not services:
        raise ScenarioError(f"{compose_file}: no services defined")
    return {str(name) for name in services}


def _parse_scenario(
    entry: Any,
    *,
    index: int,
    compose_file: Path,
    compose_services: set[str],
) -> Scenario:
    if not isinstance(entry, Mapping):
        raise ScenarioError(f"scenario #{index} must be a mapping")
    scenario_id = str(entry.get("id") or "").strip()
    if not scenario_id:
        raise ScenarioError(f"scenario #{index}: id is required")

    def text(key: str) -> str:
        value = entry.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ScenarioError(f"scenario {scenario_id}: {key} is required")
        return value.strip()

    title = text("title")
    spec_ref = text("spec_ref")

    raw_services = entry.get("services")
    if not isinstance(raw_services, list) or not raw_services:
        raise ScenarioError(f"scenario {scenario_id}: services must be a non-empty list")
    services = tuple(str(item) for item in raw_services)
    unknown = [name for name in services if name not in compose_services]
    if unknown:
        raise ScenarioError(
            f"scenario {scenario_id}: service(s) {', '.join(unknown)} not in {compose_file.name}; "
            f"known services: {', '.join(sorted(compose_services))}"
        )

    inject = _parse_commands(entry.get("inject"), scenario_id=scenario_id, field_name="inject")
    restore = _parse_commands(entry.get("restore"), scenario_id=scenario_id, field_name="restore")
    expectations = _parse_expectations(entry.get("expectations"), scenario_id=scenario_id)

    raw_timeout = entry.get("timeout_s")
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int) or raw_timeout <= 0:
        raise ScenarioError(f"scenario {scenario_id}: timeout_s must be a positive integer")

    raw_verify = entry.get("verify_before_restore", True)
    if not isinstance(raw_verify, bool):
        raise ScenarioError(f"scenario {scenario_id}: verify_before_restore must be a boolean")

    notes = entry.get("notes") or ""
    if not isinstance(notes, str):
        raise ScenarioError(f"scenario {scenario_id}: notes must be a string")

    return Scenario(
        id=scenario_id,
        title=title,
        spec_ref=spec_ref,
        services=services,
        inject=inject,
        restore=restore,
        expectations=expectations,
        timeout_s=raw_timeout,
        verify_before_restore=raw_verify,
        notes=notes.strip(),
    )


def _parse_commands(raw: Any, *, scenario_id: str, field_name: str) -> tuple[tuple[str, ...], ...]:
    if not isinstance(raw, list) or not raw:
        raise ScenarioError(f"scenario {scenario_id}: {field_name} must be a non-empty list of commands")
    commands: list[tuple[str, ...]] = []
    for item in raw:
        if isinstance(item, str):
            argv = tuple(shlex.split(item))
        elif isinstance(item, list) and item and all(isinstance(part, str) for part in item):
            argv = tuple(item)
        else:
            raise ScenarioError(
                f"scenario {scenario_id}: {field_name} entries must be command strings or argv lists"
            )
        if not argv:
            raise ScenarioError(f"scenario {scenario_id}: {field_name} contains an empty command")
        if argv[0] != "docker":
            raise ScenarioError(
                f"scenario {scenario_id}: {field_name} command must call the docker CLI, got {argv[0]!r}"
            )
        commands.append(argv)
    return tuple(commands)


def _parse_expectations(raw: Any, *, scenario_id: str) -> tuple[Expectation, ...]:
    if not isinstance(raw, list) or not raw:
        raise ScenarioError(f"scenario {scenario_id}: expectations must be a non-empty list")
    expectations: list[Expectation] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ScenarioError(f"scenario {scenario_id}: each expectation must be a mapping")
        path = item.get("path")
        op = item.get("op")
        if not isinstance(path, str) or not path.strip():
            raise ScenarioError(f"scenario {scenario_id}: expectation path is required")
        if not isinstance(op, str) or op not in _OPS:
            raise ScenarioError(
                f"scenario {scenario_id}: unknown expectation op {op!r}; expected one of {sorted(_OPS)}"
            )
        value = item.get("value")
        _validate_value(scenario_id=scenario_id, path=path, op=op, value=value, present="value" in item)
        description = item.get("description") or ""
        if not isinstance(description, str):
            raise ScenarioError(f"scenario {scenario_id}: expectation description must be a string")
        expectations.append(
            Expectation(path=path.strip(), op=op, value=value, description=description.strip())
        )
    return tuple(expectations)


def _validate_value(*, scenario_id: str, path: str, op: str, value: Any, present: bool) -> None:
    if op in _UNARY_OPS:
        return
    if not present:
        raise ScenarioError(f"scenario {scenario_id}: expectation {path!r} ({op}) needs a value")
    if op in _NUMERIC_OPS and (isinstance(value, bool) or not isinstance(value, int | float)):
        raise ScenarioError(f"scenario {scenario_id}: expectation {path!r} ({op}) needs a numeric value")
    if op in _SEQUENCE_VALUE_OPS and not isinstance(value, list):
        raise ScenarioError(f"scenario {scenario_id}: expectation {path!r} ({op}) needs a list value")


# --------------------------------------------------------------------------- expectations


def resolve_path(snapshot: Any, path: str) -> Any:
    """Resolve a dotted path against a JSON snapshot.

    ``tasks[*].status`` collects a field over a list; ``tasks[step=extract].status`` filters by a field
    first. Missing keys never raise: they resolve to :data:`MISSING` so an expectation can fail cleanly.
    """
    head, separator, tail = path.partition(".")
    match = _SEGMENT.match(head)
    if match is None:
        raise ValueError(f"invalid expectation path segment {head!r} in {path!r}")
    key, selector = match.groups()
    if not isinstance(snapshot, Mapping) or key not in snapshot:
        return MISSING
    value = snapshot[key]

    if selector is None:
        return resolve_path(value, tail) if separator else value

    if not isinstance(value, Sequence) or isinstance(value, str | bytes):
        return MISSING
    items = list(value)
    if selector != "*":
        filter_key, _, filter_value = selector.partition("=")
        items = [
            item for item in items if isinstance(item, Mapping) and str(item.get(filter_key)) == filter_value
        ]
    return _collect(items, tail)


def _collect(items: Sequence[Any], tail: str) -> list[Any]:
    collected: list[Any] = []
    for item in items:
        value = resolve_path(item, tail) if tail else item
        if value is not MISSING:
            collected.append(value)
    return collected


def evaluate(
    snapshot: Mapping[str, Any],
    expectations: Sequence[Expectation],
) -> tuple[CheckResult, ...]:
    """Evaluate every expectation; the caller passes only when all results are ``ok``."""
    return tuple(_evaluate_one(snapshot, expectation) for expectation in expectations)


def _evaluate_one(snapshot: Mapping[str, Any], expectation: Expectation) -> CheckResult:
    actual = resolve_path(snapshot, expectation.path)
    if actual is MISSING:
        return CheckResult(expectation=expectation, ok=False, actual="<missing>")
    return CheckResult(
        expectation=expectation, ok=_apply(actual, expectation.op, expectation.value), actual=actual
    )


def _apply(actual: Any, op: str, expected: Any) -> bool:
    if op == "eq":
        return bool(actual == expected)
    if op == "ne":
        return bool(actual != expected)
    if op in {"gte", "lte"}:
        if not _is_number(actual):
            return False
        return bool(actual >= expected) if op == "gte" else bool(actual <= expected)
    if op == "in":
        return actual in expected
    if op == "not_in":
        return actual not in expected
    if op == "contains":
        if isinstance(actual, str):
            return str(expected) in actual
        if isinstance(actual, Sequence) and not isinstance(actual, str | bytes):
            return expected in list(actual)
        return False
    if op == "nonempty":
        return bool(actual)
    if op == "empty":
        return not actual
    if op in _LIST_OPS:
        if not isinstance(actual, Sequence) or isinstance(actual, str | bytes):
            return False
        items = list(actual)
        if op == "all_in":
            return bool(items) and all(item in expected for item in items)
        if op == "any_in":
            return any(item in expected for item in items)
        if op == "all_eq":
            return bool(items) and all(item == expected for item in items)
        if op == "count_gte":
            return len(items) >= expected
        if op == "count_eq":
            return len(items) == expected
        if op == "max_gte":
            numbers = [item for item in items if _is_number(item)]
            return bool(numbers) and max(numbers) >= expected
    raise ValueError(f"unknown expectation op {op!r}")


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


# --------------------------------------------------------------------------- dry-run


def dry_run(scenarios: Sequence[Scenario]) -> str:
    """Render the commands of every scenario; nothing is executed and no API is contacted."""
    lines = ["# T92 chaos drills — dry-run: printing commands only, nothing is executed", ""]
    for scenario in scenarios:
        lines.append(
            f"# {scenario.id} — {scenario.title} (timeout {scenario.timeout_s}s, "
            f"{'verify before restore' if scenario.verify_before_restore else 'verify after restore'})"
        )
        lines.extend(shlex.join(argv) for argv in scenario.inject)
        lines.extend(shlex.join(argv) for argv in scenario.restore)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------- API snapshot


class SnapshotClient:
    """Read the evidence the expectations look at: project, issues, tasks, latest rule run and health."""

    def __init__(
        self,
        base_url: str = DEFAULT_API_BASE_URL,
        *,
        token: str = "",
        timeout_s: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._token = token
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout_s,
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> SnapshotClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def snapshot(self, project_id: str) -> dict[str, Any]:
        project_path = f"/api/v1/projects/{project_id}"
        project = self._get(project_path)
        if not isinstance(project, Mapping):
            raise SnapshotError(f"GET {project_path} did not return a JSON object")
        rule_run = self._get(f"{project_path}/rule-runs/latest", allow=(404,))
        return {
            "project": project,
            "issues": self._get(f"{project_path}/issues"),
            "tasks": self._get(f"{project_path}/tasks"),
            "rule_run": rule_run,
            "health": self._get("/api/v1/healthz"),
            "ready": self._get("/readyz", allow=(503,)),
            "fetched_at": datetime.now(UTC).isoformat(),
        }

    def _get(self, path: str, *, allow: tuple[int, ...] = ()) -> Any:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        try:
            response = self._client.get(path, headers=headers)
        except httpx.HTTPError as exc:
            raise SnapshotError(f"GET {path} failed: {type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400 and response.status_code not in allow:
            raise SnapshotError(f"GET {path} returned {response.status_code}: {response.text[:300]}")
        try:
            return response.json()
        except ValueError as exc:
            raise SnapshotError(f"GET {path} did not return JSON") from exc


# --------------------------------------------------------------------------- execution


def subprocess_runner(argv: Sequence[str]) -> int:
    """Run one command (no shell) and return its exit code."""
    completed = subprocess.run(list(argv), check=False)  # noqa: S603 - argv is validated to start with docker
    return int(completed.returncode)


def _run_commands(commands: Sequence[Sequence[str]], runner: Callable[[Sequence[str]], int]) -> None:
    for argv in commands:
        print(f"+ {shlex.join(argv)}", flush=True)
        code = runner(argv)
        if code != 0:
            raise ChaosError(f"command exited with {code}: {shlex.join(argv)}")


def run_scenario(
    scenario: Scenario,
    *,
    snapshot: Callable[[], Mapping[str, Any]],
    runner: Callable[[Sequence[str]], int] = subprocess_runner,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> ScenarioOutcome:
    """Inject the fault, wait for the expectations (or recover first), and always restore.

    The restore commands run in a ``finally`` block, so a failed injection, an API error, a failed
    expectation or an interrupted script never leaves the dependency stopped (edge case T92).
    """
    started = clock()
    status = "passed"
    checks: tuple[CheckResult, ...] = ()
    snapshot_data: Mapping[str, Any] | None = None
    error: str | None = None
    restore_error: str | None = None
    restored = False
    checks_after_restore = not scenario.verify_before_restore

    try:
        _run_commands(scenario.inject, runner)
        if scenario.verify_before_restore:
            status, checks, snapshot_data = _wait_for_expectations(
                scenario,
                snapshot=snapshot,
                poll_interval_s=poll_interval_s,
                sleep=sleep,
                clock=clock,
            )
    except Exception as exc:
        status = "error"
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            _run_commands(scenario.restore, runner)
            restored = True
        except Exception as exc:
            restore_error = f"{type(exc).__name__}: {exc}"
            status = "error"
            error = _join_errors(error, f"restore failed: {restore_error}")

    if status != "error" and checks_after_restore:
        try:
            status, checks, snapshot_data = _wait_for_expectations(
                scenario,
                snapshot=snapshot,
                poll_interval_s=poll_interval_s,
                sleep=sleep,
                clock=clock,
            )
        except Exception as exc:
            status = "error"
            error = f"{type(exc).__name__}: {exc}"

    return ScenarioOutcome(
        scenario=scenario,
        status=status,
        checks=checks,
        snapshot=snapshot_data,
        error=error,
        restore_error=restore_error,
        restored=restored,
        duration_s=max(0.0, clock() - started),
        checks_after_restore=checks_after_restore,
    )


def _wait_for_expectations(
    scenario: Scenario,
    *,
    snapshot: Callable[[], Mapping[str, Any]],
    poll_interval_s: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> tuple[str, tuple[CheckResult, ...], Mapping[str, Any]]:
    deadline = clock() + scenario.timeout_s
    last_checks: tuple[CheckResult, ...] = ()
    last_snapshot: Mapping[str, Any] = {}
    while True:
        last_snapshot = snapshot()
        last_checks = evaluate(last_snapshot, scenario.expectations)
        if all(check.ok for check in last_checks):
            return "passed", last_checks, last_snapshot
        if clock() >= deadline:
            return "failed", last_checks, last_snapshot
        sleep(poll_interval_s)


def _join_errors(first: str | None, second: str) -> str:
    return f"{first}; {second}" if first else second


# --------------------------------------------------------------------------- report


def render_report(
    outcomes: Sequence[ScenarioOutcome],
    *,
    generated_at: datetime | None = None,
) -> str:
    """Render a markdown report. It is written outside ``planning/`` on purpose (planning is planner-owned)."""
    generated_at = generated_at or datetime.now(UTC)
    passed = sum(1 for outcome in outcomes if outcome.status == "passed")
    failed = sum(1 for outcome in outcomes if outcome.status == "failed")
    errored = sum(1 for outcome in outcomes if outcome.status == "error")
    lines = [
        f"# 故障注入报告（{generated_at.date().isoformat()}）",
        "",
        f"- 场景数：{len(outcomes)}；通过：{passed}；未满足期望：{failed}；执行错误：{errored}",
        f"- 生成时间：{generated_at.isoformat()}",
        "",
    ]
    for outcome in outcomes:
        scenario = outcome.scenario
        lines.extend(
            [
                f"## {scenario.id} — {scenario.title}",
                "",
                f"- 结果：**{outcome.status}**（{outcome.duration_s:.1f}s，"
                f"{'恢复命令已执行' if outcome.restored else '恢复命令未执行'}）",
                f"- spec：{scenario.spec_ref}",
                f"- 超时：{scenario.timeout_s}s；验证位置："
                f"{'恢复之前' if scenario.verify_before_restore else '恢复之后'}",
            ]
        )
        if outcome.error:
            lines.append(f"- 错误：`{outcome.error}`")
        if outcome.restore_error:
            lines.append(f"- 恢复失败：`{outcome.restore_error}`")
        lines.extend(["", "**注入命令**", "", "```shell"])
        lines.extend(shlex.join(argv) for argv in scenario.inject)
        lines.extend(["```", "", "**恢复命令**", "", "```shell"])
        lines.extend(shlex.join(argv) for argv in scenario.restore)
        lines.extend(["```", ""])
        if outcome.checks:
            lines.extend(["| 期望 | 实际 | 结果 |", "|---|---|---|"])
            for check in outcome.checks:
                mark = "通过" if check.ok else "**未通过**"
                lines.append(
                    f"| `{check.expectation.path}` {check.expected} | {_format(check.actual)} | {mark} |"
                )
            lines.append("")
        if scenario.notes:
            lines.extend([f"> {scenario.notes}", ""])
    return "\n".join(lines).rstrip() + "\n"


def write_report(
    path: Path | str,
    outcomes: Sequence[ScenarioOutcome],
    *,
    generated_at: datetime | None = None,
) -> Path:
    report_path = Path(path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(render_report(outcomes, generated_at=generated_at), encoding="utf-8")
    return report_path


def _format(value: Any) -> str:
    if value is MISSING:
        return "`<missing>`"
    if isinstance(value, str):
        return f"`{value}`"
    try:
        return f"`{json.dumps(value, ensure_ascii=False, default=str)}`"
    except (TypeError, ValueError):  # pragma: no cover - snapshots are JSON by construction
        return f"`{value!r}`"


# --------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chaos.py",
        description="T92 fault-injection drills: stop a dependency, verify the API still degrades gracefully.",
    )
    parser.add_argument(
        "--scenarios", default=str(DEFAULT_SCENARIOS), help="scenario YAML (default: %(default)s)"
    )
    parser.add_argument(
        "--scenario",
        action="append",
        default=None,
        metavar="ID",
        help="run only this scenario (repeatable); default: all",
    )
    parser.add_argument("--list", action="store_true", help="list scenario ids and exit")
    parser.add_argument(
        "--dry-run",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="print docker commands without executing them (default: on)",
    )
    parser.add_argument("--project-id", default=None, help="project to inspect in real runs")
    parser.add_argument(
        "--token",
        default=None,
        help="dev JWT for the public API (default: $NEXUS_CHAOS_TOKEN)",
    )
    parser.add_argument("--api-base-url", default=None, help="gateway base URL (default: from the YAML)")
    parser.add_argument("--poll-interval", type=float, default=None, help="seconds between snapshots")
    parser.add_argument(
        "--report",
        default=None,
        help="markdown report path for real runs (default: docs/chaos-report-<date>.md)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        scenario_file = load_scenario_file(Path(args.scenarios), repo_root=REPO_ROOT)
    except ScenarioError as exc:
        print(f"chaos: {exc}", file=sys.stderr)
        return 2

    scenarios = list(scenario_file.scenarios)
    if args.scenario:
        known = {scenario.id for scenario in scenarios}
        unknown = [scenario_id for scenario_id in args.scenario if scenario_id not in known]
        if unknown:
            print(f"chaos: unknown scenario id(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        wanted = set(args.scenario)
        scenarios = [scenario for scenario in scenarios if scenario.id in wanted]

    if args.list:
        for scenario in scenarios:
            print(f"{scenario.id}\t{scenario.title}")
        return 0

    if args.dry_run:
        sys.stdout.write(dry_run(scenarios))
        return 0

    if not args.project_id:
        print("chaos: --project-id is required with --no-dry-run", file=sys.stderr)
        return 2
    token = args.token or os.environ.get("NEXUS_CHAOS_TOKEN", "")
    if not token:
        print("chaos: --token or NEXUS_CHAOS_TOKEN is required with --no-dry-run", file=sys.stderr)
        return 2

    api_base_url = args.api_base_url or scenario_file.api_base_url
    poll_interval_s = args.poll_interval if args.poll_interval is not None else scenario_file.poll_interval_s
    if poll_interval_s <= 0:
        print("chaos: --poll-interval must be > 0", file=sys.stderr)
        return 2

    outcomes: list[ScenarioOutcome] = []
    with SnapshotClient(api_base_url, token=token) as client:
        for scenario in scenarios:
            print(f"== {scenario.id}: {scenario.title}", flush=True)
            outcome = run_scenario(
                scenario,
                snapshot=lambda project_id=args.project_id: client.snapshot(project_id),
                poll_interval_s=poll_interval_s,
            )
            outcomes.append(outcome)
            print(f"== {scenario.id}: {outcome.status} ({outcome.duration_s:.1f}s)", flush=True)

    report_path = (
        Path(args.report)
        if args.report
        else REPO_ROOT / "docs" / f"chaos-report-{datetime.now(UTC).date().isoformat()}.md"
    )
    write_report(report_path, outcomes)
    print(f"report: {report_path}")
    return 0 if all(outcome.status == "passed" for outcome in outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
