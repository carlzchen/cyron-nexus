"""Offline evaluation harness for suites E1–E10 (T61).

Public entry points::

    from eval.harness import EvalPorts, evaluate, load_dataset

    dataset = load_dataset("E2", "2026-10")
    result = evaluate("E2", dataset.meta, dataset.cases, EvalPorts(extract=...))

``services/agent/src/nexus_agent/eval_runner.run_suite`` wraps the same calls with
persistence into ``eval_runs`` / ``eval_cases``.
"""

from .dataset import (
    SUITES,
    Dataset,
    DatasetError,
    assert_dataset_splits,
    assert_scope_disjoint,
    dataset_meta,
    load_dataset,
)
from .metrics import Confusion, average, character_accuracy, decimal_str
from .ports import EvalPorts, MissingPort, PortFn
from .runners import (
    RUNNERS,
    build_runner,
    evaluate,
    parse_jmeter_results,
    summarize_jmeter_results,
)
from .types import CaseResult, EvalCase, EvalRunResult, SuiteResult, jsonable

__all__ = [
    "RUNNERS",
    "SUITES",
    "CaseResult",
    "Confusion",
    "Dataset",
    "DatasetError",
    "EvalCase",
    "EvalPorts",
    "EvalRunResult",
    "MissingPort",
    "PortFn",
    "SuiteResult",
    "assert_dataset_splits",
    "assert_scope_disjoint",
    "average",
    "build_runner",
    "character_accuracy",
    "dataset_meta",
    "decimal_str",
    "evaluate",
    "jsonable",
    "load_dataset",
    "parse_jmeter_results",
    "summarize_jmeter_results",
]
