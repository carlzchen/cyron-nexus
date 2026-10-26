"""Evaluate the fine-tuned extractor against the test split (spec §21 E4, SC-3).

The model is called through an OpenAI-compatible ``/v1/chat/completions`` endpoint (vLLM +
``vllm-metal``, or ``mlx_lm.server``).  The URL, model name and optional API key come from arguments::

    uv run --all-packages --frozen python scripts/finetune/eval.py finetune-data/test.jsonl \
        --base-url http://127.0.0.1:8080/v1 --model extract-lora

Scoring (merge-key matching, illegal JSON = failed case) lives in
:mod:`nexus_finetune.evalmetrics`; this module only owns argument parsing, HTTP and printing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from nexus_finetune.dataset import read_jsonl
from nexus_finetune.evalmetrics import CaseResult, aggregate_results, evaluate_sample

__all__ = ["call_model", "chat_completions_url", "main"]


def chat_completions_url(base_url: str) -> str:
    """Normalise a base URL to ``.../v1/chat/completions`` (tolerates a trailing ``/v1``)."""
    url = base_url.rstrip("/")
    if url.endswith("/v1"):
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def call_model(
    *,
    base_url: str,
    model: str,
    messages: Sequence[dict[str, str]],
    api_key: str | None = None,
    timeout: float = 120.0,
    max_tokens: int = 2048,
) -> str:
    """POST one chat request and return the assistant content."""
    payload = json.dumps(
        {
            "model": model,
            "messages": list(messages),
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "stream": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(  # noqa: S310 - user-supplied local URL
        chat_completions_url(base_url),
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - user-supplied local URL
            body = response.read().decode("utf-8")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"model request failed: {exc}") from exc
    try:
        document = json.loads(body)
        content = document["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"unexpected model response: {body[:300]}") from exc
    return str(content)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate the fine-tuned extractor on the test split")
    parser.add_argument("dataset", type=Path, help="test.jsonl produced by build_dataset.py")
    parser.add_argument("--base-url", required=True, help="OpenAI-compatible base URL (vLLM / mlx_lm.server)")
    parser.add_argument("--model", default="extract-lora", help="served model or LoRA adapter name")
    parser.add_argument(
        "--api-key",
        default=os.environ.get("NEXUS_EVAL_API_KEY"),
        help="optional Bearer token (default: NEXUS_EVAL_API_KEY)",
    )
    parser.add_argument("--timeout", type=float, default=120.0, help="per-request timeout in seconds")
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--workers", type=int, default=4, help="parallel requests")
    parser.add_argument("--limit", type=int, default=None, help="evaluate only the first N samples")
    parser.add_argument("--report", type=Path, default=None, help="write the JSON report here")
    return parser


def _request_messages(record: dict[str, Any]) -> list[dict[str, str]]:
    messages = record.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("sample has no messages")
    if messages[-1].get("role") != "assistant":
        raise ValueError("sample does not end with an assistant label")
    return [dict(message) for message in messages[:-1]]


def _print_report(report: dict[str, Any]) -> None:
    print(f"cases={report['cases']}  json_valid_rate={report['json_valid_rate']:.4f}")
    pass_rate = report["verification_pass_rate"]
    print(
        "verification_pass_rate="
        + ("n/a" if pass_rate is None else f"{pass_rate:.4f}")
        + f"  predicted_facts={report['predicted_facts']}"
    )
    for kind, metrics in report["per_kind"].items():
        print(
            f"{kind:<24} P={metrics['precision']:.4f} R={metrics['recall']:.4f} "
            f"F1={metrics['f1']:.4f} (tp={metrics['tp']} fp={metrics['fp']} fn={metrics['fn']})"
        )
    micro = report["micro"]
    macro = report["macro"]
    print(f"{'micro':<24} P={micro['precision']:.4f} R={micro['recall']:.4f} F1={micro['f1']:.4f}")
    print(f"{'macro':<24} P={macro['precision']:.4f} R={macro['recall']:.4f} F1={macro['f1']:.4f}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        records = read_jsonl(args.dataset)
    except (OSError, ValueError) as exc:
        print(f"读取数据集失败: {exc}", file=sys.stderr)
        return 1
    if args.limit is not None:
        records = records[: args.limit]
    if not records:
        print(f"{args.dataset} 没有样本", file=sys.stderr)
        return 2

    def run(record: dict[str, Any]) -> CaseResult:
        output = call_model(
            base_url=args.base_url,
            model=args.model,
            messages=_request_messages(record),
            api_key=args.api_key,
            timeout=args.timeout,
            max_tokens=args.max_tokens,
        )
        return evaluate_sample(record, output)

    try:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            results = list(pool.map(run, records))
    except (RuntimeError, ValueError) as exc:
        print(f"评测中断: {exc}", file=sys.stderr)
        return 1

    report = aggregate_results(results)
    _print_report(report)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"wrote {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
