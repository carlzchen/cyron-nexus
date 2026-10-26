"""Evaluation orchestration for the agent service (T61).

``run_suite`` is the body of the ``eval.run_suite`` Celery task:

1. load ``eval/datasets/<suite>/<version>/`` (the checked-in single source of truth),
2. run the pure suite runner with injected :class:`~eval.harness.ports.EvalPorts`,
3. write one ``eval_runs`` row plus one ``eval_cases`` row per annotated case,
4. return ``{run_id, suite, status, metrics, cases}`` (the shape in contracts/tasks.yaml).

The runner never calls the network or a real LLM. Production ports are supplied by the
caller (the eval panel/Celery task), which keeps CI deterministic and offline.

A dataset whose ``meta.status`` is ``pending`` is skipped: no metric is reported as ``0.0``,
because nothing has been annotated yet. The run row is still written with
``metrics.skipped = true`` so the panel can show the coverage gap.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import update

from eval.harness import (
    EvalPorts,
    EvalRunResult,
    SuiteResult,
    assert_dataset_splits,
    evaluate,
    load_dataset,
)
from eval.harness.types import CaseResult, jsonable
from nexus_common.db import Repository, session_scope
from nexus_common.errors import NexusError
from nexus_common.models import EvalCase as EvalCaseRow
from nexus_common.models import EvalDataset
from nexus_common.models import EvalRun as EvalRunRow

#: Suites whose contract (contracts/tasks.yaml#eval.run_suite) requires a model version.
MODEL_VERSION_SUITES: frozenset[str] = frozenset({"E4", "E6"})
#: A "running" row older than this is treated as crashed instead of blocking the suite forever.
STALE_RUN_AFTER = timedelta(seconds=7200)
DEFAULT_ACTOR = "svc:eval"


class EvalStore(Protocol):
    """Persistence port so orchestration can be unit-tested without Postgres."""

    def start_run(
        self,
        *,
        suite: str,
        dataset_version: str,
        config: dict[str, Any],
        model_version_id: uuid.UUID | None,
        actor: str,
    ) -> uuid.UUID: ...

    def add_cases(
        self,
        run_id: uuid.UUID,
        cases: Sequence[CaseResult],
        *,
        actor: str,
    ) -> None: ...

    def finish_run(
        self,
        run_id: uuid.UUID,
        *,
        status: str,
        metrics: dict[str, Any],
        notes: str | None,
        finished_at: datetime,
    ) -> None: ...


class _RunRepo(Repository[EvalRunRow]):
    model = EvalRunRow


class _CaseRepo(Repository[EvalCaseRow]):
    model = EvalCaseRow


class _DatasetRepo(Repository[EvalDataset]):
    model = EvalDataset


class DatabaseEvalStore:
    """Default store: platform-scope rows (no RLS), actor ``svc:eval``."""

    def start_run(
        self,
        *,
        suite: str,
        dataset_version: str,
        config: dict[str, Any],
        model_version_id: uuid.UUID | None,
        actor: str,
    ) -> uuid.UUID:
        cutoff = datetime.now(UTC) - STALE_RUN_AFTER
        with session_scope(None) as session:
            running = _RunRepo(session).list(
                EvalRunRow.suite == suite,
                EvalRunRow.status == "running",
                EvalRunRow.started_at >= cutoff,
                limit=1,
            )
            if running:
                raise NexusError(
                    "EVAL_RUNNING",
                    f"suite {suite} already has a running evaluation; retry when it finishes",
                )
            datasets = _DatasetRepo(session).list(
                EvalDataset.suite == suite,
                EvalDataset.version == dataset_version,
                limit=1,
            )
            row = _RunRepo(session).add(
                suite=suite,
                dataset_version=dataset_version,
                config=jsonable(config),
                metrics={},
                status="running",
                model_version_id=model_version_id,
                dataset_id=datasets[0].id if datasets else None,
                created_by=actor,
                updated_by=actor,
            )
            return row.id

    def add_cases(
        self,
        run_id: uuid.UUID,
        cases: Sequence[CaseResult],
        *,
        actor: str,
    ) -> None:
        if not cases:
            return
        with session_scope(None) as session:
            for case in cases:
                _CaseRepo(session).add(
                    run_id=run_id,
                    case_key=case.case_key,
                    expected=jsonable(case.expected or {}),
                    actual=jsonable(case.actual),
                    passed=case.passed,
                    note=case.note,
                    created_by=actor,
                )

    def finish_run(
        self,
        run_id: uuid.UUID,
        *,
        status: str,
        metrics: dict[str, Any],
        notes: str | None,
        finished_at: datetime,
    ) -> None:
        with session_scope(None) as session:
            session.execute(
                update(EvalRunRow)
                .where(EvalRunRow.id == run_id)
                .values(
                    status=status,
                    metrics=jsonable(metrics),
                    notes=notes,
                    finished_at=finished_at,
                )
            )


class InMemoryEvalStore:
    """Small in-process store for tests and ``--no-db`` experiments.

    It keeps every run, so a repeated suite visibly appends a new run instead of overwriting.
    """

    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []
        self.cases: list[dict[str, Any]] = []

    def start_run(
        self,
        *,
        suite: str,
        dataset_version: str,
        config: dict[str, Any],
        model_version_id: uuid.UUID | None,
        actor: str,
    ) -> uuid.UUID:
        run_id = uuid.uuid4()
        self.runs.append(
            {
                "id": run_id,
                "suite": suite,
                "dataset_version": dataset_version,
                "config": config,
                "model_version_id": model_version_id,
                "actor": actor,
                "metrics": {},
                "status": "running",
                "finished_at": None,
            }
        )
        return run_id

    def add_cases(
        self,
        run_id: uuid.UUID,
        cases: Sequence[CaseResult],
        *,
        actor: str,
    ) -> None:
        for case in cases:
            self.cases.append(
                {
                    "run_id": run_id,
                    "case_key": case.case_key,
                    "expected": case.expected,
                    "actual": case.actual,
                    "passed": case.passed,
                    "note": case.note,
                    "actor": actor,
                }
            )

    def finish_run(
        self,
        run_id: uuid.UUID,
        *,
        status: str,
        metrics: dict[str, Any],
        notes: str | None,
        finished_at: datetime,
    ) -> None:
        for run in self.runs:
            if run["id"] == run_id:
                run.update(status=status, metrics=metrics, notes=notes, finished_at=finished_at)
                return
        raise LookupError(f"eval run {run_id} not found")


def _model_version_id(suite: str, config: dict[str, Any]) -> uuid.UUID | None:
    raw = config.get("model_version_id")
    if raw is None or raw == "":
        if suite in MODEL_VERSION_SUITES:
            raise NexusError(
                "VALIDATION_ERROR",
                f"suite {suite} requires config.model_version_id (contracts/tasks.yaml#eval.run_suite)",
            )
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError) as exc:
        raise NexusError("VALIDATION_ERROR", f"config.model_version_id must be a UUID, got {raw!r}") from exc


def _notes_text(result: SuiteResult) -> str | None:
    if not result.notes:
        return None
    return "\n".join(result.notes)[:4000]


def run_suite(
    suite: str,
    dataset_version: str,
    config: dict[str, Any] | None = None,
    *,
    ports: EvalPorts | None = None,
    dataset_root: str | None = None,
    store: EvalStore | None = None,
    persist: bool = True,
) -> EvalRunResult:
    """Run one suite and persist ``eval_runs`` / ``eval_cases``.

    Args:
        suite: ``E1``..``E10``.
        dataset_version: directory name under ``eval/datasets/<suite>/`` (for example ``2026-10``).
        config: free-form task config; ``model_version_id`` is mandatory for E4/E6 and
            ``requested_by`` becomes the audit actor.
        ports: callables producing actual model outputs. Missing ports raise ``MissingPort``.
        dataset_root: override ``eval/datasets`` (tests/fixtures).
        store: persistence override (default :class:`DatabaseEvalStore`).
        persist: set false for a dry run; a synthetic run id is returned and nothing is written.

    Returns a plain dict so Celery's JSON serializer can transport it unchanged.
    """
    settings = dict(config or {})
    model_version_id = _model_version_id(suite, settings)
    actor = str(settings.get("requested_by") or DEFAULT_ACTOR)

    dataset = load_dataset(suite, dataset_version, root=dataset_root)
    assert_dataset_splits(suite, dataset.meta, version=dataset_version, root=dataset_root)

    active_store: EvalStore | None = None
    if persist:
        active_store = store if store is not None else DatabaseEvalStore()
        run_id = active_store.start_run(
            suite=suite,
            dataset_version=dataset_version,
            config=settings,
            model_version_id=model_version_id,
            actor=actor,
        )
    else:
        run_id = uuid.uuid4()

    finished_at = datetime.now(UTC)
    try:
        result = evaluate(
            suite,
            dataset.meta,
            dataset.cases,
            ports if ports is not None else EvalPorts(),
            settings,
        )
        finished_at = datetime.now(UTC)
    except Exception as exc:
        if active_store is not None:
            active_store.finish_run(
                run_id,
                status="failed",
                metrics={"suite": suite, "error": f"{type(exc).__name__}: {exc}"},
                notes=str(exc)[:4000],
                finished_at=datetime.now(UTC),
            )
        raise

    metrics = dict(result.metrics)
    # ``skipped`` stays visible in metrics while the DB/task status remains the contract's
    # succeeded|failed pair (a pending dataset is not a failure).
    metrics["suite_status"] = result.status
    if active_store is not None:
        try:
            active_store.add_cases(run_id, result.cases, actor=actor)
            active_store.finish_run(
                run_id,
                status="succeeded",
                metrics=metrics,
                notes=_notes_text(result),
                finished_at=finished_at,
            )
        except Exception as exc:
            active_store.finish_run(
                run_id,
                status="failed",
                metrics={"suite": suite, "error": f"{type(exc).__name__}: {exc}"},
                notes=str(exc)[:4000],
                finished_at=datetime.now(UTC),
            )
            raise

    return {
        "run_id": str(run_id),
        "suite": suite,
        "status": "succeeded",
        "metrics": jsonable(metrics),
        "cases": len(result.cases),
    }


__all__ = [
    "DEFAULT_ACTOR",
    "MODEL_VERSION_SUITES",
    "DatabaseEvalStore",
    "EvalStore",
    "InMemoryEvalStore",
    "run_suite",
]
