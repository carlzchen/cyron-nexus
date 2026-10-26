"""Build chat-format JSONL for the extractor LoRA (spec §20, M4).

Example::

    uv run --all-packages --frozen python scripts/finetune/build_dataset.py \
        --out-dir finetune-data

Reads Postgres (``NEXUS_DATABASE_URL``; override with ``--db-url``), keeps only
``verify_status in ('verified', 'verified_fuzzy')`` facts from public documents, assembles one chat
sample per fact-bearing slice, splits by document and writes ``train.jsonl`` / ``valid.jsonl`` /
``test.jsonl``.  Private documents (``documents.org_id`` non-null) are excluded.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from nexus_finetune.dataset import (
    VERIFY_STATUSES,
    DatasetRecords,
    SplitResult,
    build_dataset,
    load_records,
    write_jsonl,
)
from nexus_finetune.schemas import PROMPT_VERSION

__all__ = ["main"]

Loader = Callable[[], DatasetRecords]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build the Qwen3 extractor distillation dataset")
    parser.add_argument("--out-dir", type=Path, default=Path("finetune-data"), help="output directory")
    parser.add_argument("--db-url", default=None, help="override NEXUS_DATABASE_URL")
    parser.add_argument("--prompt-version", default=PROMPT_VERSION, help="extraction prompt version")
    parser.add_argument("--seed", type=int, default=42, help="document shuffle seed")
    parser.add_argument("--train-ratio", type=float, default=0.8)
    parser.add_argument("--valid-ratio", type=float, default=0.1)
    parser.add_argument("--test-ratio", type=float, default=0.1)
    parser.add_argument(
        "--min-docs",
        type=int,
        default=3,
        help="minimum number of public documents (one each for train/valid/test by default)",
    )
    return parser


def _summary(split: SplitResult) -> str:
    train = len(split.train)
    valid = len(split.valid)
    test = len(split.test)
    docs = len(split.train_docs) + len(split.valid_docs) + len(split.test_docs)
    return f"samples={train + valid + test} (train={train}, valid={valid}, test={test}), docs={docs}"


def main(argv: Sequence[str] | None = None, *, loader: Loader = load_records) -> int:
    """CLI entry point; returns the process exit code (non-zero means the dataset was not built)."""
    args = _parser().parse_args(argv)
    if args.db_url:
        os.environ["NEXUS_DATABASE_URL"] = args.db_url

    try:
        records = loader()
    except Exception as exc:
        print(f"读取 Postgres 失败: {exc}", file=sys.stderr)
        return 1

    verified_facts = [fact for fact in records.facts if fact.verify_status in VERIFY_STATUSES]
    if not verified_facts:
        print(
            "没有任何已校验事实（verify_status in verified/verified_fuzzy）；"
            "请先完成抽取并通过引用校验，再构建微调数据集。",
            file=sys.stderr,
        )
        return 2

    try:
        split = build_dataset(
            records,
            prompt_version=args.prompt_version,
            seed=args.seed,
            train_ratio=args.train_ratio,
            valid_ratio=args.valid_ratio,
            test_ratio=args.test_ratio,
        )
    except (ValueError, FileNotFoundError) as exc:
        print(f"构建数据集失败: {exc}", file=sys.stderr)
        return 2

    if not split.all_samples:
        print("没有任何可用样本：事实没有匹配到切片，或所有文档都是私有资料。", file=sys.stderr)
        return 2

    public_docs = set(split.train_docs) | set(split.valid_docs) | set(split.test_docs)
    if len(public_docs) < args.min_docs or not split.test or not split.valid:
        print(
            f"公开文档不足（需要至少 {args.min_docs} 个才能划分 train/valid/test，"
            f"当前 {len(public_docs)} 个）；请先补齐公开招股书/问询回复。",
            file=sys.stderr,
        )
        return 3

    args.out_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(split.train, args.out_dir / "train.jsonl")
    write_jsonl(split.valid, args.out_dir / "valid.jsonl")
    write_jsonl(split.test, args.out_dir / "test.jsonl")
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "prompt_version": args.prompt_version,
        "seed": args.seed,
        "ratios": {
            "train": args.train_ratio,
            "valid": args.valid_ratio,
            "test": args.test_ratio,
        },
        "verified_facts": len(verified_facts),
        "samples": {
            "train": len(split.train),
            "valid": len(split.valid),
            "test": len(split.test),
        },
        "documents": {
            "train": split.train_docs,
            "valid": split.valid_docs,
            "test": split.test_docs,
        },
    }
    (args.out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(_summary(split))
    print(f"wrote {args.out_dir}/train.jsonl, valid.jsonl, test.jsonl, manifest.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
