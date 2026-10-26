"""Evaluation runs and the SC dashboard (contracts/openapi.yaml tags: eval).

Every route is platform_admin only. Execution is delegated to the agent service (`eval.run_suite`); the
gateway reads ``eval_runs``/``eval_cases`` and assembles the summary cards.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import EvalCase, EvalRun
from nexus_contracts.generated.api import (
    EvalCase as EvalCaseOut,
)
from nexus_contracts.generated.api import (
    EvalMetric,
    EvalRunCreate,
    EvalRunDetail,
    EvalRunPage,
    EvalSuite,
    EvalSummary,
    Suite,
    TrendItem,
)
from nexus_contracts.generated.api import (
    EvalRun as EvalRunOut,
)
from nexus_gateway.deps import RequestIdJSONResponse, gateway_principal, validate_request_id
from nexus_gateway.middleware import call_internal, rate_limit, write_audit

router = APIRouter(
    tags=["eval"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)

SuiteName = Literal["E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8", "E9", "E10"]
SUITE_NAMES = ("E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8", "E9", "E10")
SC_TARGETS: tuple[tuple[str, str, str, Decimal], ...] = (
    ("recall", "SC-1 抽取召回率", "0.90", Decimal("0.90")),
    ("precision", "SC-2 抽取准确率", "0.90", Decimal("0.90")),
    ("f1", "SC-3 抽取 F1", "0.85", Decimal("0.85")),
    ("quote_pass_rate", "SC-4 引用通过率", "0.95", Decimal("0.95")),
)


def _require_platform_admin(principal: Principal) -> None:
    if not principal.has("platform_admin"):
        raise NexusError("FORBIDDEN", "platform_admin role required")


def _suite(value: str) -> EvalSuite:
    return EvalSuite(root=cast(SuiteName, value))


def _run_model(row: EvalRun) -> EvalRunOut:
    return EvalRunOut(
        id=row.id,
        suite=_suite(row.suite),
        dataset_version=row.dataset_version,
        model_version_id=row.model_version_id,
        status=row.status,  # type: ignore[arg-type]
        metrics=row.metrics or {},
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def _metric_value(metrics: dict[str, Any], key: str) -> str | None:
    value = metrics.get(key)
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("value")
    if value is None:
        return None
    if isinstance(value, float):
        return format(Decimal(str(value)), "f")
    return str(value)


def _passed(value: str | None, target: Decimal) -> bool:
    if value is None:
        return False
    try:
        return Decimal(value) >= target
    except (InvalidOperation, ValueError):
        return False


def _latest_runs(session: Any) -> dict[str, EvalRun]:
    rows = list(
        session.execute(
            select(EvalRun).where(EvalRun.is_deleted == 0).order_by(EvalRun.started_at.desc(), EvalRun.id)
        )
        .scalars()
        .all()
    )
    latest: dict[str, EvalRun] = {}
    for row in rows:
        latest.setdefault(row.suite, row)
    return latest


@router.get(
    "/eval/runs",
    response_model=EvalRunPage,
    response_class=RequestIdJSONResponse,
    operation_id="listEvalRuns",
)
def list_eval_runs(
    current: Annotated[Principal, Depends(gateway_principal)],
    suite: Annotated[str | None, Query(pattern="^E(10|[1-9])$")] = None,
    status: Annotated[str | None, Query(pattern="^(running|succeeded|failed)$")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> EvalRunPage:
    _require_platform_admin(current)
    clauses: list[Any] = [EvalRun.is_deleted == 0]
    if suite is not None:
        clauses.append(EvalRun.suite == suite)
    if status is not None:
        clauses.append(EvalRun.status == status)
    with session_scope(current.org_id) as session:
        total = int(session.execute(select(func.count()).select_from(EvalRun).where(*clauses)).scalar_one())
        rows = list(
            session.execute(
                select(EvalRun)
                .where(*clauses)
                .order_by(EvalRun.started_at.desc(), EvalRun.id)
                .offset((page - 1) * size)
                .limit(size)
            )
            .scalars()
            .all()
        )
        items = [_run_model(row) for row in rows]
    return EvalRunPage(items=items, page=page, size=size, total=total)


@router.post(
    "/eval/runs",
    response_model=EvalRunOut,
    status_code=202,
    response_class=RequestIdJSONResponse,
    operation_id="startEvalRun",
)
def start_eval_run(
    body: EvalRunCreate,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> EvalRunOut:
    _require_platform_admin(current)
    actor = current.actor or f"user:{current.user_id or current.org_id}"
    with session_scope(current.org_id) as session:
        running = session.execute(
            select(EvalRun.id)
            .where(
                EvalRun.suite == body.suite.root,
                EvalRun.status == "running",
                EvalRun.is_deleted == 0,
            )
            .limit(1)
        ).scalar_one_or_none()
        if running is not None:
            raise NexusError("EVAL_RUNNING", "this suite is already running")

    accepted = call_internal(
        current,
        "agent",
        "POST",
        "/internal/agent/eval/runs",
        payload={
            "suite": body.suite.root,
            "dataset_version": body.dataset_version,
            "model_version_id": str(body.model_version_id) if body.model_version_id else None,
            "config": body.config or {},
            "requested_by": actor,
        },
    )
    if not isinstance(accepted, dict):  # pragma: no cover - contract violation upstream
        raise NexusError("UPSTREAM_UNAVAILABLE", "agent returned an invalid eval response")
    run_id = uuid.UUID(str(accepted["run_id"]))
    write_audit(current, "eval.run.start", "eval_run", run_id, suite=body.suite.root)

    with session_scope(current.org_id) as session:
        row = session.get(EvalRun, run_id)
        if row is not None and row.is_deleted == 0:
            return _run_model(row)
    return EvalRunOut(
        id=run_id,
        suite=_suite(body.suite.root),
        dataset_version=body.dataset_version,
        model_version_id=body.model_version_id,
        status="running",
        metrics={},
        started_at=datetime.now(UTC),
        finished_at=None,
    )


@router.get(
    "/eval/runs/{run_id}",
    response_model=EvalRunDetail,
    response_class=RequestIdJSONResponse,
    operation_id="getEvalRun",
)
def get_eval_run(
    run_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> EvalRunDetail:
    _require_platform_admin(current)
    with session_scope(current.org_id) as session:
        row = session.get(EvalRun, run_id)
        if row is None or row.is_deleted != 0:
            raise NexusError("EVAL_RUN_NOT_FOUND", "eval run not found")
        cases = list(
            session.execute(select(EvalCase).where(EvalCase.run_id == run_id).order_by(EvalCase.case_key))
            .scalars()
            .all()
        )
        base = _run_model(row)
        return EvalRunDetail(
            id=base.id,
            suite=base.suite,
            dataset_version=base.dataset_version,
            model_version_id=base.model_version_id,
            status=base.status,
            metrics=base.metrics,
            started_at=base.started_at,
            finished_at=base.finished_at,
            cases=[
                EvalCaseOut(
                    case_key=case.case_key,
                    expected=case.expected or {},
                    actual=cast(dict[str, Any] | None, case.actual),
                    passed=bool(case.passed),
                    note=case.note,
                )
                for case in cases
            ],
        )


@router.get(
    "/eval/summary",
    response_model=EvalSummary,
    response_class=RequestIdJSONResponse,
    operation_id="getEvalSummary",
)
def get_eval_summary(
    current: Annotated[Principal, Depends(gateway_principal)],
) -> EvalSummary:
    _require_platform_admin(current)
    with session_scope(current.org_id) as session:
        latest = _latest_runs(session)
        suites: list[Suite] = []
        for name in SUITE_NAMES:
            history = list(
                session.execute(
                    select(EvalRun)
                    .where(EvalRun.suite == name, EvalRun.is_deleted == 0)
                    .order_by(EvalRun.started_at.desc(), EvalRun.id)
                    .limit(20)
                )
                .scalars()
                .all()
            )
            trend = [
                TrendItem(started_at=row.started_at, metrics=row.metrics or {}) for row in reversed(history)
            ]
            suites.append(
                Suite(
                    suite=_suite(name),
                    latest_run=_run_model(history[0]) if history else None,
                    trend=trend,
                )
            )

    metrics: dict[str, Any] = {}
    for row in latest.values():
        for key, value in (row.metrics or {}).items():
            metrics.setdefault(key, value)
    sc = [
        EvalMetric(
            key=key,
            label=label,
            value=_metric_value(metrics, key),
            target=target_text,
            passed=_passed(_metric_value(metrics, key), target),
        )
        for key, label, target_text, target in SC_TARGETS
    ]
    return EvalSummary(generated_at=datetime.now(UTC), sc=sc, suites=suites)


__all__ = ["router"]
