"""Dataset loading and split assertions for ``eval/datasets/<suite>/<version>/``."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .types import EvalCase

SUITES: tuple[str, ...] = tuple(f"E{i}" for i in range(1, 11))
SUITE_PATTERN = re.compile(r"^E(10|[1-9])$")


class DatasetError(ValueError):
    """The dataset directory is missing, malformed or inconsistent with its suite."""


@dataclass(frozen=True)
class Dataset:
    suite: str
    version: str
    directory: Path
    meta: dict[str, Any]
    cases: tuple[EvalCase, ...]

    @property
    def annotated(self) -> tuple[EvalCase, ...]:
        return tuple(case for case in self.cases if case.scored)

    @property
    def pending(self) -> tuple[EvalCase, ...]:
        return tuple(case for case in self.cases if not case.scored)

    @property
    def status(self) -> str:
        return str(self.meta.get("status", "pending"))


def default_dataset_root() -> Path:
    """``<repo>/eval/datasets`` regardless of the process working directory."""
    return Path(__file__).resolve().parents[1] / "datasets"


def dataset_directory(root: Path | str | None, suite: str, version: str) -> Path:
    base = Path(root) if root is not None else default_dataset_root()
    return base / suite / version


def load_dataset(
    suite: str,
    version: str,
    *,
    root: Path | str | None = None,
) -> Dataset:
    """Load and lightly validate one checked-in dataset version.

    Full schema validation lives in ``eval/tests/test_datasets.py`` (T40); the harness only rejects
    what would make scoring meaningless (missing files, suite mismatch, annotated without expected).
    """
    if not SUITE_PATTERN.fullmatch(suite):
        raise DatasetError(f"unknown eval suite {suite!r} (expected E1..E10)")
    if not version or "/" in version or version in {".", ".."}:
        raise DatasetError(f"invalid dataset version {version!r}")

    directory = dataset_directory(root, suite, version)
    meta_path = directory / "meta.json"
    cases_path = directory / "cases.jsonl"
    if not meta_path.is_file() or not cases_path.is_file():
        raise DatasetError(f"dataset {suite}/{version} not found under {directory}")

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DatasetError(f"{meta_path}: invalid JSON: {exc}") from exc
    if not isinstance(meta, dict):
        raise DatasetError(f"{meta_path}: meta must be an object")
    if meta.get("suite") != suite or meta.get("version") != version:
        raise DatasetError(
            f"{meta_path}: suite/version {meta.get('suite')!r}/{meta.get('version')!r} "
            f"does not match {suite}/{version}"
        )

    cases: list[EvalCase] = []
    for lineno, line in enumerate(cases_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            raise DatasetError(f"{cases_path}:{lineno}: blank lines are not JSON objects")
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DatasetError(f"{cases_path}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise DatasetError(f"{cases_path}:{lineno}: a case must be a JSON object")
        try:
            cases.append(EvalCase.from_dict(raw))
        except ValueError as exc:
            raise DatasetError(f"{cases_path}:{lineno}: {exc}") from exc

    keys = [case.case_key for case in cases]
    duplicates = sorted({key for key in keys if keys.count(key) > 1})
    if duplicates:
        raise DatasetError(f"{cases_path}: duplicate case_key(s) {duplicates}")

    return Dataset(suite=suite, version=version, directory=directory, meta=meta, cases=tuple(cases))


def dataset_meta(
    suite: str,
    version: str,
    *,
    root: Path | str | None = None,
) -> dict[str, Any] | None:
    """Read just ``meta.json`` when it exists (used for cross-suite split assertions)."""
    path = dataset_directory(root, suite, version) / "meta.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def assert_scope_disjoint(
    primary_name: str,
    primary_scope: list[str] | tuple[str, ...],
    others: dict[str, list[str] | tuple[str, ...]],
) -> None:
    """Raise when a company appears in two scopes (spec §20: split by company, never by row)."""
    primary = set(primary_scope)
    for name, scope in others.items():
        overlap = primary & set(scope)
        if overlap:
            raise ValueError(
                f"company scope overlap between {primary_name} and {name}: {sorted(overlap)} "
                "(train/eval splits must be disjoint)"
            )


def assert_dataset_splits(
    suite: str,
    meta: dict[str, Any],
    *,
    version: str,
    root: Path | str | None = None,
) -> None:
    """Enforce the E2/E3/E4 company split before scoring.

    * E4 splits its own evaluation companies from the companies used to train/derive the model.
    * E3 synthetic companies must not touch E4's eval or training scope nor E2's prospectus scope.
    """
    if suite not in {"E3", "E4"}:
        return

    e4 = dataset_meta("E4", version, root=root)
    e2 = dataset_meta("E2", version, root=root)
    if e4 is None:
        return

    config = e4.get("config") or {}
    eval_scope = list(config.get("eval_company_scope") or e4.get("company_scope") or [])
    train_scope = list(config.get("training_company_scope") or [])

    if suite == "E4":
        assert_scope_disjoint("E4 evaluation", eval_scope, {"E4 training": train_scope})
        return

    assert_scope_disjoint(
        "E3",
        list(meta.get("company_scope") or []),
        {"E4 evaluation": eval_scope, "E4 training": train_scope},
    )
    if e2 is not None:
        assert_scope_disjoint(
            "E3",
            list(meta.get("company_scope") or []),
            {"E2": list(e2.get("company_scope") or [])},
        )
