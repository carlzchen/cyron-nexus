"""Dataset building and evaluation helpers for the M4 Qwen3 LoRA distillation (spec §20).

The package is intentionally importable without a database: only :func:`nexus_finetune.dataset.load_records`
touches Postgres.  Everything used to assemble / split / score samples is a pure function so it can be
unit-tested offline (``uv run --all-packages --frozen pytest tests/finetune``).
"""

from __future__ import annotations

__all__ = ["dataset", "evalmetrics", "schemas"]
