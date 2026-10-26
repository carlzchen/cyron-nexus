"""CLI entry for ``make eval SUITE=E2 DATASET=2026-10``.

Run from the repository root::

    uv run --all-packages --frozen python -m eval.scripts.run_eval \
        --suite E2 --dataset 2026-10 --ports-module my_ports --out eval-report.json

``--ports-module`` accepts ``module`` or ``module:factory``. The factory must return an
:class:`eval.harness.ports.EvalPorts` instance. Without it the suite fails loudly with a
``MissingPort`` error: the harness deliberately has no hidden network/LLM path.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eval.harness import EvalPorts
from nexus_agent.eval_runner import DEFAULT_ACTOR, InMemoryEvalStore, run_suite


def _parse_config(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    if raw.startswith("@"):
        text = Path(raw[1:]).read_text(encoding="utf-8")
    else:
        text = raw
    value = json.loads(text)
    if not isinstance(value, dict):
        raise SystemExit("--config must decode to a JSON object")
    return value


def _load_ports(spec: str | None) -> EvalPorts | None:
    if not spec:
        return None
    module_name, _, attribute = spec.partition(":")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute or "build_ports", None)
    if factory is None:
        raise SystemExit(
            f"{module_name} has no {attribute or 'build_ports'}(); expose a factory returning EvalPorts"
        )
    ports = factory()
    if not isinstance(ports, EvalPorts):
        raise SystemExit(f"{spec}() must return EvalPorts, got {type(ports).__name__}")
    return ports


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one evaluation suite and emit a JSON report")
    parser.add_argument("--suite", required=True, choices=[f"E{i}" for i in range(1, 11)])
    parser.add_argument("--dataset", required=True, help="dataset version directory, e.g. 2026-10")
    parser.add_argument("--config", default=None, help="JSON object or @path/to/config.json")
    parser.add_argument("--dataset-root", default=None, help="override eval/datasets")
    parser.add_argument("--ports-module", default=None, help="module[:factory] returning EvalPorts")
    parser.add_argument("--actor", default=DEFAULT_ACTOR, help="audit actor written to eval_runs")
    parser.add_argument("--out", default=None, help="report path (default: stdout)")
    parser.add_argument(
        "--no-persist",
        action="store_true",
        help="score with an in-memory store (no database rows, useful for a smoke run)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = _parse_config(args.config)
    config.setdefault("requested_by", args.actor)
    store = InMemoryEvalStore() if args.no_persist else None
    try:
        result = run_suite(
            args.suite,
            args.dataset,
            config,
            ports=_load_ports(args.ports_module),
            dataset_root=args.dataset_root,
            store=store,
            persist=not args.no_persist,
        )
    except Exception as exc:
        report = {
            "generated_at": datetime.now(UTC).isoformat(),
            "suite": args.suite,
            "dataset_version": args.dataset,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }
        _write(report, args.out)
        return 1

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "suite": result["suite"],
        "dataset_version": args.dataset,
        "run_id": result["run_id"],
        "status": result["status"],
        "cases": result["cases"],
        "metrics": result["metrics"],
    }
    _write(report, args.out)
    return 0


def _write(report: dict[str, Any], out: str | None) -> None:
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if out:
        Path(out).write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
