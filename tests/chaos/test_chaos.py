"""Unit tests for the T92 chaos drills (``scripts/chaos/``), spec section 17 / SC-5.

Coverage map:

* AC1 - ``test_every_scenario_is_complete`` plus the ``loader_rejects_*`` cases: every scenario has
  inject/restore/expectations/timeout and every service exists in ``deploy/compose/docker-compose.yml``.
* AC2 - ``test_dry_run_prints_commands_without_executing`` and ``test_main_dry_run_needs_no_project``:
  commands only, nothing executed, restore lines after inject lines.
* AC3 - ``test_checker_*`` / ``test_expectation_operator``: the expectation evaluator accepts satisfying
  API snapshots and rejects non-satisfying ones.
* edge case - ``test_restore_*``: the restore command runs from ``finally`` when injection fails, when the
  API snapshot raises, when a check times out, and even on ``KeyboardInterrupt``.
"""

from __future__ import annotations

import copy
import importlib.util
import shlex
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CHAOS_PATH = REPO_ROOT / "scripts" / "chaos" / "chaos.py"
SCENARIOS_PATH = REPO_ROOT / "scripts" / "chaos" / "scenarios.yaml"
COMPOSE_PATH = REPO_ROOT / "deploy" / "compose" / "docker-compose.yml"

REQUIRED_SCENARIOS = {
    "neo4j-down",
    "minio-down",
    "model-server-down",
    "redis-down",
    "deepseek-503",
    "worker-kill",
}


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CHAOS = _load_module("nexus_chaos", CHAOS_PATH)


@pytest.fixture(scope="module")
def scenario_file() -> Any:
    return CHAOS.load_scenario_file(SCENARIOS_PATH, repo_root=REPO_ROOT)


def _make_scenario(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "id": "fake-scenario",
        "title": "fake scenario",
        "spec_ref": "spec §17.3",
        "services": ("neo4j",),
        "inject": (("docker", "compose", "stop", "neo4j"),),
        "restore": (("docker", "compose", "start", "neo4j"),),
        "expectations": (CHAOS.Expectation(path="project.degraded_level", op="gte", value=1),),
        "timeout_s": 5,
        "verify_before_restore": True,
        "notes": "",
    }
    values.update(overrides)
    return CHAOS.Scenario(**values)


def _passing_snapshot() -> dict[str, Any]:
    return {"project": {"degraded_level": 1, "status": "reviewing"}}


def _mutated_scenario_file(tmp_path: Path, mutate: Any) -> Path:
    data = yaml.safe_load(SCENARIOS_PATH.read_text(encoding="utf-8"))
    mutate(data)
    path = tmp_path / "scenarios.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- AC1: scenario file


def test_every_scenario_is_complete(scenario_file: Any) -> None:
    compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    compose_services = set(compose["services"])
    assert {scenario.id for scenario in scenario_file.scenarios} == REQUIRED_SCENARIOS

    for scenario in scenario_file.scenarios:
        assert scenario.inject, f"{scenario.id}: inject is empty"
        assert scenario.restore, f"{scenario.id}: restore is empty"
        assert scenario.expectations, f"{scenario.id}: expectations are empty"
        assert scenario.timeout_s > 0, f"{scenario.id}: timeout must be positive"
        assert scenario.services, f"{scenario.id}: no compose service declared"
        assert set(scenario.services) <= compose_services, (
            f"{scenario.id}: unknown service(s) {set(scenario.services) - compose_services}"
        )
        for argv in (*scenario.inject, *scenario.restore):
            assert argv[0] == "docker", f"{scenario.id}: non-docker command {argv}"


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda data: data["scenarios"][0].pop("timeout_s"), "timeout_s"),
        (lambda data: data["scenarios"][0].update({"inject": []}), "inject"),
        (lambda data: data["scenarios"][0].update({"restore": []}), "restore"),
        (lambda data: data["scenarios"][0].update({"expectations": []}), "expectations"),
        (lambda data: data["scenarios"][0].update({"services": []}), "services"),
        (lambda data: data["scenarios"][0].update({"services": ["not-a-service"]}), "not-a-service"),
        (
            lambda data: data["scenarios"][0]["expectations"][0].update({"op": "wat"}),
            "unknown expectation op",
        ),
        (
            lambda data: data["scenarios"][0].update({"inject": ["curl http://127.0.0.1:8000/healthz"]}),
            "docker CLI",
        ),
        (
            lambda data: data["scenarios"][0]["expectations"][0].update({"op": "in", "value": "not-a-list"}),
            "list value",
        ),
        (
            lambda data: data["scenarios"][0]["expectations"][0].update({"op": "gte", "value": "3"}),
            "numeric value",
        ),
        (lambda data: data["scenarios"].append(copy.deepcopy(data["scenarios"][0])), "duplicate scenario id"),
    ],
)
def test_loader_rejects_incomplete_scenarios(tmp_path: Path, mutate: Any, message: str) -> None:
    path = _mutated_scenario_file(tmp_path, mutate)
    with pytest.raises(CHAOS.ScenarioError, match=message):
        CHAOS.load_scenario_file(path, repo_root=REPO_ROOT)


def test_loader_rejects_unknown_compose_file(tmp_path: Path) -> None:
    path = _mutated_scenario_file(
        tmp_path, lambda data: data.update({"compose_file": "deploy/compose/missing-compose.yml"})
    )
    with pytest.raises(CHAOS.ScenarioError, match="cannot read compose file"):
        CHAOS.load_scenario_file(path, repo_root=REPO_ROOT)


def test_chaos_overrides_only_patch_base_services() -> None:
    """The drill overrides must not invent services that shadow real compose ones (spec 8.3)."""
    base = set(yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"])
    overrides = sorted((REPO_ROOT / "scripts" / "chaos" / "compose").glob("*.yml"))
    assert overrides, "no chaos compose overrides found"
    for path in overrides:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        services = data.get("services") if isinstance(data, dict) else None
        assert isinstance(services, dict)
        assert services, f"{path.name}: no services"
        # fake-deepseek is drill-only; every other key must be a real compose service.
        extra = set(services) - base
        assert extra <= {"fake-deepseek"}, f"{path.name}: unknown service(s) {extra}"
    fake = yaml.safe_load((REPO_ROOT / "scripts/chaos/compose/deepseek-503.yml").read_text(encoding="utf-8"))
    assert fake["services"]["fake-deepseek"]["networks"] == ["backend"]


# --------------------------------------------------------------------------- AC2: dry-run


def test_dry_run_prints_commands_without_executing(
    scenario_file: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    executed: list[Any] = []

    def fail_runner(argv: Any) -> int:
        executed.append(tuple(argv))
        raise AssertionError("dry-run must not execute commands")

    monkeypatch.setattr(CHAOS, "subprocess_runner", fail_runner)

    output = CHAOS.dry_run(scenario_file.scenarios)

    assert executed == []
    lines = [line for line in output.splitlines() if line and not line.startswith("#")]
    assert lines, "dry-run printed no commands"
    assert all(line.startswith("docker ") for line in lines), lines

    for scenario in scenario_file.scenarios:
        inject_positions = [lines.index(shlex.join(argv)) for argv in scenario.inject]
        restore_positions = [lines.index(shlex.join(argv)) for argv in scenario.restore]
        assert max(inject_positions) < min(restore_positions), f"{scenario.id}: restore before inject"


def test_main_dry_run_needs_no_project(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("dry-run must not call subprocess.run")

    monkeypatch.setattr(CHAOS.subprocess, "run", fail_run)

    code = CHAOS.main(["--scenarios", str(SCENARIOS_PATH), "--dry-run"])

    assert code == 0
    out = capsys.readouterr().out
    assert "docker compose" in out
    assert "stop neo4j" in out
    assert "start neo4j" in out


def test_main_rejects_unknown_scenario(capsys: pytest.CaptureFixture[str]) -> None:
    code = CHAOS.main(["--scenarios", str(SCENARIOS_PATH), "--scenario", "nope"])
    assert code == 2
    assert "unknown scenario id" in capsys.readouterr().err


def test_main_requires_project_and_token_for_real_run(capsys: pytest.CaptureFixture[str]) -> None:
    code = CHAOS.main(["--scenarios", str(SCENARIOS_PATH), "--no-dry-run"])
    assert code == 2
    assert "--project-id" in capsys.readouterr().err


# --------------------------------------------------------------------------- AC3: expectation checks


def test_checker_passes_matching_snapshot(scenario_file: Any) -> None:
    scenario = next(item for item in scenario_file.scenarios if item.id == "neo4j-down")
    snapshot = {
        "project": {"status": "reviewing", "degraded_level": 3},
        "rule_run": {
            "status": "succeeded",
            "backend": "pg_snapshot",
            "degraded_level": 3,
            "coverage": [{"rule_id": "CN-01"}],
        },
    }

    checks = CHAOS.evaluate(snapshot, scenario.expectations)

    assert len(checks) == len(scenario.expectations)
    assert all(check.ok for check in checks), [check for check in checks if not check.ok]


def test_checker_rejects_mismatched_snapshot(scenario_file: Any) -> None:
    scenario = next(item for item in scenario_file.scenarios if item.id == "neo4j-down")
    snapshot = {
        "project": {"status": "reviewing", "degraded_level": 2},
        "rule_run": {
            "status": "succeeded",
            "backend": "neo4j",
            "degraded_level": 3,
            "coverage": [{"rule_id": "CN-01"}],
        },
    }

    checks = CHAOS.evaluate(snapshot, scenario.expectations)
    failed = {check.expectation.path for check in checks if not check.ok}

    assert failed == {"project.degraded_level", "rule_run.backend"}


def test_checker_rejects_missing_path() -> None:
    expectations = (
        CHAOS.Expectation(path="project.degraded_level", op="gte", value=1),
        CHAOS.Expectation(path="rule_run.backend", op="eq", value="pg_snapshot"),
    )
    checks = CHAOS.evaluate({"project": {}}, expectations)
    assert [check.ok for check in checks] == [False, False]
    assert checks[0].actual == "<missing>"


def test_checker_filters_task_list() -> None:
    snapshot = {
        "tasks": [
            {"step": "ingest", "status": "succeeded", "attempts": 1},
            {"step": "extract", "status": "succeeded", "attempts": 2},
            {"step": "extract", "status": "failed", "attempts": 3},
        ]
    }
    expectations = (
        CHAOS.Expectation(path="tasks[step=extract].status", op="any_in", value=["failed"]),
        CHAOS.Expectation(path="tasks[step=extract].attempts", op="max_gte", value=3),
        CHAOS.Expectation(path="tasks[*].step", op="all_in", value=["ingest", "extract"]),
        CHAOS.Expectation(path="tasks[step=parse].status", op="all_in", value=["succeeded"]),
    )

    checks = CHAOS.evaluate(snapshot, expectations)

    assert [check.ok for check in checks] == [True, True, True, False]


@pytest.mark.parametrize(
    ("path", "op", "value", "expected"),
    [
        ("n", "eq", 3, True),
        ("n", "eq", 4, False),
        ("n", "ne", 4, True),
        ("n", "ne", 3, False),
        ("n", "gte", 3, True),
        ("n", "gte", 4, False),
        ("n", "lte", 3, True),
        ("n", "lte", 2, False),
        ("text", "in", ["paid", "unpaid"], True),
        ("text", "in", ["unpaid"], False),
        ("text", "not_in", ["unpaid"], True),
        ("text", "not_in", ["paid"], False),
        ("text", "contains", "ai", True),
        ("text", "contains", "zz", False),
        ("nums", "nonempty", None, True),
        ("empty", "nonempty", None, False),
        ("empty", "empty", None, True),
        ("nums", "empty", None, False),
        ("items[*].k", "all_in", ["a", "b"], True),
        ("items[*].k", "all_in", ["a"], False),
        ("items[*].k", "any_in", ["b"], True),
        ("items[*].k", "any_in", ["z"], False),
        ("items[*].k", "all_eq", "a", False),
        ("nums", "count_gte", 3, True),
        ("nums", "count_gte", 4, False),
        ("nums", "count_eq", 3, True),
        ("nums", "count_eq", 2, False),
        ("nums", "max_gte", 3, True),
        ("nums", "max_gte", 4, False),
        ("items[k=b].v", "all_eq", 2, True),
        ("items[k=c].v", "all_eq", 2, False),
        ("nope", "eq", None, False),
        ("text", "gte", 1, False),
    ],
)
def test_expectation_operator(path: str, op: str, value: Any, expected: bool) -> None:
    snapshot = {
        "n": 3,
        "text": "paid",
        "items": [{"k": "a", "v": 1}, {"k": "b", "v": 2}],
        "nums": [1, 2, 3],
        "empty": [],
    }
    expectation = CHAOS.Expectation(path=path, op=op, value=value)
    result = CHAOS.evaluate(snapshot, (expectation,))[0]
    assert result.ok is expected


# --------------------------------------------------------------------------- edge case: finally restore


def test_restore_runs_when_injection_fails() -> None:
    executed: list[tuple[str, ...]] = []

    def runner(argv: Any) -> int:
        executed.append(tuple(argv))
        if "stop" in argv:
            raise RuntimeError("docker unavailable")
        return 0

    outcome = CHAOS.run_scenario(
        _make_scenario(),
        snapshot=lambda: pytest.fail("must not poll after a failed injection"),
        runner=runner,
        sleep=lambda _: None,
    )

    assert executed == [("docker", "compose", "stop", "neo4j"), ("docker", "compose", "start", "neo4j")]
    assert outcome.status == "error"
    assert outcome.restored is True
    assert "docker unavailable" in (outcome.error or "")


def test_restore_runs_when_snapshot_raises() -> None:
    executed: list[tuple[str, ...]] = []

    def runner(argv: Any) -> int:
        executed.append(tuple(argv))
        return 0

    def snapshot() -> dict[str, Any]:
        raise CHAOS.SnapshotError("GET /api/v1/projects/x returned 500")

    outcome = CHAOS.run_scenario(_make_scenario(), snapshot=snapshot, runner=runner, sleep=lambda _: None)

    assert executed[-1] == ("docker", "compose", "start", "neo4j")
    assert outcome.status == "error"
    assert outcome.restored is True
    assert "SnapshotError" in (outcome.error or "")


def test_restore_runs_when_expectations_time_out() -> None:
    executed: list[tuple[str, ...]] = []
    now = [0.0]

    def runner(argv: Any) -> int:
        executed.append(tuple(argv))
        return 0

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += max(seconds, 1.0)

    scenario = _make_scenario(
        timeout_s=2,
        expectations=(CHAOS.Expectation(path="project.degraded_level", op="gte", value=99),),
    )
    outcome = CHAOS.run_scenario(
        scenario,
        snapshot=_passing_snapshot,
        runner=runner,
        poll_interval_s=0.1,
        sleep=sleep,
        clock=clock,
    )

    assert outcome.status == "failed"
    assert outcome.restored is True
    assert outcome.checks
    assert not outcome.checks[0].ok
    assert executed[0] == ("docker", "compose", "stop", "neo4j")
    assert executed[-1] == ("docker", "compose", "start", "neo4j")


def test_restore_runs_on_keyboard_interrupt() -> None:
    executed: list[tuple[str, ...]] = []

    def runner(argv: Any) -> int:
        executed.append(tuple(argv))
        if "stop" in argv:
            raise KeyboardInterrupt
        return 0

    with pytest.raises(KeyboardInterrupt):
        CHAOS.run_scenario(_make_scenario(), snapshot=_passing_snapshot, runner=runner)

    assert executed[-1] == ("docker", "compose", "start", "neo4j")


def test_restore_failure_marks_outcome_error() -> None:
    def runner(argv: Any) -> int:
        if "start" in argv:
            raise RuntimeError("compose start failed")
        return 0

    outcome = CHAOS.run_scenario(_make_scenario(), snapshot=_passing_snapshot, runner=runner)

    assert outcome.status == "error"
    assert outcome.restored is False
    assert "compose start failed" in (outcome.restore_error or "")
    assert "restore failed" in (outcome.error or "")


def test_checks_after_restore_for_worker_kill_scenario(scenario_file: Any) -> None:
    scenario = next(item for item in scenario_file.scenarios if item.id == "worker-kill")
    events: list[str] = []

    def runner(argv: Any) -> int:
        events.append("inject" if "kill" in argv else "restore")
        return 0

    def snapshot() -> dict[str, Any]:
        events.append("snapshot")
        return {
            "project": {"status": "reviewing"},
            "issues": {"failed_tasks": []},
            "tasks": [
                {"step": "extract", "status": "succeeded", "attempts": 2},
                {"step": "extract", "status": "succeeded", "attempts": 1},
            ],
        }

    outcome = CHAOS.run_scenario(scenario, snapshot=snapshot, runner=runner, sleep=lambda _: None)

    assert events == ["inject", "restore", "snapshot"]
    assert outcome.status == "passed"
    assert outcome.checks_after_restore is True
    assert all(check.ok for check in outcome.checks)


# --------------------------------------------------------------------------- report


def test_report_renders_outcomes(tmp_path: Path) -> None:
    scenario = _make_scenario()
    check = CHAOS.CheckResult(
        expectation=CHAOS.Expectation(path="project.degraded_level", op="gte", value=1),
        ok=True,
        actual=1,
    )
    failure = CHAOS.CheckResult(
        expectation=CHAOS.Expectation(path="rule_run.backend", op="eq", value="pg_snapshot"),
        ok=False,
        actual="neo4j",
    )
    outcomes = [
        CHAOS.ScenarioOutcome(
            scenario=scenario,
            status="passed",
            checks=(check,),
            restored=True,
            duration_s=1.5,
        ),
        CHAOS.ScenarioOutcome(
            scenario=_make_scenario(id="other"),
            status="failed",
            checks=(failure,),
            restored=True,
            duration_s=2.0,
        ),
    ]
    generated_at = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)

    text = CHAOS.render_report(outcomes, generated_at=generated_at)

    assert "2026-10-26" in text
    assert "fake-scenario" in text
    assert "other" in text
    assert "passed" in text
    assert "failed" in text
    assert "docker compose stop neo4j" in text
    assert "**未通过**" in text

    written = CHAOS.write_report(tmp_path / "report.md", outcomes, generated_at=generated_at)
    assert written.exists()
    assert written.read_text(encoding="utf-8") == text
