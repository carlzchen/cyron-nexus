"""T93 unit tests: dataset assembly/split and evaluation metrics (no database, no network)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import build_dataset
import jsonschema
import pytest

from nexus_finetune.dataset import (
    DatasetRecords,
    FactRecord,
    Sample,
    SliceRecord,
    build_samples,
    split_samples,
)
from nexus_finetune.evalmetrics import aggregate_results, evaluate_sample
from nexus_finetune.schemas import extraction_schema, payload_schema


def _shareholder_payload(holder: str, company: str, ratio: str = "0.1") -> dict[str, object]:
    return {
        "holder_name": holder,
        "holder_type": "natural_person",
        "company_name": company,
        "is_direct": True,
        "ratio": {"value": ratio, "raw_text": f"{float(ratio) * 100:.2f}%"},
    }


def _fact(
    doc_id: str,
    holder: str,
    page: int,
    *,
    kind: str = "shareholder",
    quote: str | None = None,
    company: str | None = None,
) -> FactRecord:
    if kind == "shareholder":
        payload = _shareholder_payload(holder, company or f"{doc_id}股份有限公司")
    elif kind == "officer":
        payload = {
            "person_name": holder,
            "company_name": company or f"{doc_id}股份有限公司",
            "positions": ["director"],
            "position_text": "董事长",
        }
    else:
        payload = {
            "counterparty_name": holder,
            "year": 2024,
            "amount": {"value": "1000000", "currency": "CNY", "unit_text": "万元"},
            "is_natural_person": False,
        }
    return FactRecord(
        doc_id=doc_id,
        kind=kind,
        payload=payload,
        quote=quote or f"{holder}持有公司股份",
        page_start=page,
        page_end=page,
        verify_status="verified",
    )


def _slice(
    doc_id: str,
    page: int,
    *,
    text: str,
    kind: str = "shareholder",
    is_table: bool = False,
) -> SliceRecord:
    return SliceRecord(
        doc_id=doc_id,
        fact_kind=kind,
        section_path="第五节 发行人基本情况/七、股本",
        page_start=page,
        page_end=page,
        is_table=is_table,
        text=text,
    )


def _records_for(doc_id: str) -> tuple[list[FactRecord], list[SliceRecord]]:
    facts = [
        _fact(doc_id, f"{doc_id}-股东甲", 1, quote=f"{doc_id}-股东甲持有公司股份"),
        _fact(doc_id, f"{doc_id}-股东乙", 2, quote=f"{doc_id}-股东乙持有公司股份"),
    ]
    slices = [
        _slice(doc_id, 1, text=f"{doc_id}-股东甲持有公司股份 10%", is_table=True),
        _slice(doc_id, 2, text=f"{doc_id}-股东乙持有公司股份 5%"),
    ]
    return facts, slices


# --------------------------------------------------------------------------- AC1


def test_build_samples_assembles_chat_messages_and_schema_valid_assistant() -> None:
    """AC1: every sample has system/user/assistant and a contract-valid assistant object."""
    prompt = "# 抽取任务：股东与持股（shareholder）\n只返回 JSON。"
    facts = [
        _fact("doc-1", "张伟", 6, quote="张伟持有发行人 10% 的股份"),
        _fact("doc-1", "李四", 6, quote="李四持有发行人 5% 的股份"),
        _fact("doc-1", "王五", 6, kind="officer", quote="王五担任董事长"),
    ]
    slice_ = _slice(
        "doc-1",
        6,
        text="股东名称 | 持股比例\n张伟 | 10%\n李四 | 5%",
        is_table=True,
    )

    samples = build_samples(facts, [slice_], {"shareholder": prompt})

    assert len(samples) == 1
    sample = samples[0]
    assert [message["role"] for message in sample.messages] == ["system", "user", "assistant"]
    assert sample.messages[0]["content"] == prompt

    user = json.loads(sample.messages[1]["content"])
    assert user["fact_kind"] == "shareholder"
    assert user["slices"] == [
        {
            "section_path": "第五节 发行人基本情况/七、股本",
            "page_start": 6,
            "page_end": 6,
            "is_table": True,
            "text": "股东名称 | 持股比例\n张伟 | 10%\n李四 | 5%",
        }
    ]

    assistant = json.loads(sample.messages[2]["content"])
    assert [item["kind"] for item in assistant["facts"]] == ["shareholder", "shareholder"]
    assert [item["payload"]["holder_name"] for item in assistant["facts"]] == ["张伟", "李四"]
    assert assistant["facts"][0]["quote"] == "张伟持有发行人 10% 的股份"
    assert assistant["facts"][0]["page_start"] == 6
    assert assistant["facts"][0]["page_end"] == 6

    # The acceptance criterion is a schema check, not just a shape check.
    jsonschema.validate(instance=assistant, schema=extraction_schema())
    for item in assistant["facts"]:
        jsonschema.validate(instance=item["payload"], schema=payload_schema(item["kind"]))

    # Officer facts must never leak into a shareholder sample.
    assert all(item["payload"]["holder_name"] != "王五" for item in assistant["facts"])


def test_build_samples_drops_unverified_facts() -> None:
    """Only verified / verified_fuzzy facts may become labels (spec §11.2)."""
    unverified = FactRecord(
        doc_id="doc-1",
        kind="shareholder",
        payload=_shareholder_payload("赵六", "示例股份"),
        quote="赵六持有公司股份",
        page_start=1,
        page_end=1,
        verify_status="unverified",
    )
    samples = build_samples(
        [unverified],
        [_slice("doc-1", 1, text="赵六持有公司股份")],
        {"shareholder": "prompt"},
    )
    assert samples == []


# --------------------------------------------------------------------------- AC2


def test_split_keeps_each_document_whole_and_excludes_private_documents() -> None:
    """AC2: a document appears in exactly one split; private documents are filtered out."""
    public_docs = ("doc-a", "doc-b", "doc-c")
    facts: list[FactRecord] = []
    slices: list[SliceRecord] = []
    for doc_id in (*public_docs, "doc-private"):
        doc_facts, doc_slices = _records_for(doc_id)
        facts.extend(doc_facts)
        slices.extend(doc_slices)

    samples = build_samples(
        facts,
        slices,
        {"shareholder": "prompt"},
        private_doc_ids={"doc-private"},
    )
    # Two samples per public document (one per page/slice).
    assert len(samples) == 6
    assert {sample.doc_id for sample in samples} == set(public_docs)

    # Defense in depth: even if a private sample were constructed elsewhere, the splitter drops it.
    private_sample = Sample(
        doc_id="doc-private",
        fact_kind="shareholder",
        is_private=True,
        messages=[],
        label={"facts": []},
    )
    split = split_samples([*samples, private_sample], seed=7)

    assert "doc-private" not in set(split.train_docs) | set(split.valid_docs) | set(split.test_docs)
    assert len(split.train) + len(split.valid) + len(split.test) == 6

    disjoint = (
        set(split.train_docs).isdisjoint(split.valid_docs)
        and set(split.train_docs).isdisjoint(split.test_docs)
        and set(split.valid_docs).isdisjoint(split.test_docs)
    )
    assert disjoint
    assert set(split.train_docs) | set(split.valid_docs) | set(split.test_docs) == set(public_docs)
    assert split.train_docs
    assert split.valid_docs
    assert split.test_docs

    for doc_id in public_docs:
        appearances = sum(
            any(sample.doc_id == doc_id for sample in part) for part in (split.train, split.valid, split.test)
        )
        assert appearances == 1, f"{doc_id} leaked into more than one split"
        assert sum(1 for sample in split.all_samples if sample.doc_id == doc_id) == 2


# --------------------------------------------------------------------------- AC3


def _gold_sample(doc_id: str, facts: Sequence[FactRecord], slice_text: str) -> Sample:
    label = {"facts": [fact.extraction_item() for fact in facts]}
    return Sample(
        doc_id=doc_id,
        fact_kind=facts[0].kind,
        is_private=False,
        messages=[
            {"role": "system", "content": "prompt"},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "fact_kind": facts[0].kind,
                        "slices": [
                            {
                                "section_path": "股本",
                                "page_start": 1,
                                "page_end": 1,
                                "is_table": False,
                                "text": slice_text,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            },
            {"role": "assistant", "content": json.dumps(label, ensure_ascii=False)},
        ],
        label=label,
    )


def test_eval_metrics_match_hand_calculation_and_illegal_json_is_failure() -> None:
    """AC3: P/R/F1 by merge_key and illegal JSON scores as a totally failed case."""
    gold_a = _fact("doc-a", "张伟", 1, quote="张伟持有发行人 10% 的股份")
    gold_b = _fact("doc-a", "李四", 1, quote="李四持有发行人 5% 的股份")
    extra_c = _fact("doc-a", "王五", 1, quote="王五持有发行人 3% 的股份")

    sample_one = _gold_sample(
        "doc-a", [gold_a, gold_b], "张伟持有发行人 10% 的股份；李四持有发行人 5% 的股份"
    )
    sample_two = _gold_sample("doc-b", [gold_a], "张伟持有发行人 10% 的股份")

    good_prediction = json.dumps(
        {"facts": [gold_a.extraction_item(), extra_c.extraction_item()]},
        ensure_ascii=False,
    )
    first = evaluate_sample(sample_one, good_prediction)
    assert first.json_valid is True
    assert first.counts["shareholder"].tp == 1
    assert first.counts["shareholder"].fp == 1
    assert first.counts["shareholder"].fn == 1
    # Only 张伟's quote is in the input slice; 王五's quote is fabricated.
    assert first.predicted_facts == 2
    assert first.verified_facts == 1

    second = evaluate_sample(sample_two, '{"facts": [')
    assert second.json_valid is False
    assert second.counts["shareholder"].tp == 0
    assert second.counts["shareholder"].fp == 0
    assert second.counts["shareholder"].fn == 1
    assert second.predicted_facts == 0

    report = aggregate_results([first, second])
    shareholder = report["per_kind"]["shareholder"]
    assert shareholder["tp"] == 1
    assert shareholder["fp"] == 1
    assert shareholder["fn"] == 2
    assert shareholder["precision"] == pytest.approx(0.5)
    assert shareholder["recall"] == pytest.approx(1 / 3)
    assert shareholder["f1"] == pytest.approx(0.4)
    assert report["json_valid_rate"] == pytest.approx(0.5)
    assert report["verification_pass_rate"] == pytest.approx(0.5)
    assert report["micro"]["precision"] == pytest.approx(0.5)
    assert report["micro"]["recall"] == pytest.approx(1 / 3)


def test_eval_counts_schema_invalid_output_as_failure() -> None:
    gold = _fact("doc-a", "张伟", 1)
    sample = _gold_sample("doc-a", [gold], "张伟持有公司股份")
    # Valid JSON but missing the required page fields -> not a valid extraction object.
    broken = json.dumps({"facts": [{"kind": "shareholder", "payload": gold.payload, "quote": gold.quote}]})
    result = evaluate_sample(sample, broken)
    assert result.json_valid is False
    assert result.counts["shareholder"].fn == 1
    assert result.counts["shareholder"].tp == 0


# --------------------------------------------------------------------------- edge case


def test_build_dataset_cli_exits_nonzero_when_no_verified_facts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Edge case: clear message and non-zero exit code when there are no verified facts."""
    exit_code = build_dataset.main(
        ["--out-dir", str(tmp_path)],
        loader=lambda: DatasetRecords(),
    )

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "没有任何已校验事实" in captured.err
    assert not (tmp_path / "train.jsonl").exists()
