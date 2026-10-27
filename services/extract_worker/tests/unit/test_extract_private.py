"""T54: private-material extraction (contracts, visit records, confirmations).

Unit tests replace the repository layer and the pg session with in-memory recorders; the LLM calls
still go through the real `nexus_common.llm.complete_json` routing (FakeLLM = local vLLM).
"""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import jsonschema
import pytest

import nexus_extract_worker.tasks  # noqa: F401  (registers the Celery task)
from nexus_common import tasks as common_tasks
from nexus_common.celery_app import app
from nexus_common.errors import NexusError
from nexus_common.llm import FakeLLM, set_document_org_lookup
from nexus_extract_worker import tasks_private
from nexus_extract_worker.repo import contracts
from nexus_extract_worker.repo import private as private_repo

ORG_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
PROJECT_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
DOC_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
RUN_ID = uuid.UUID("44444444-4444-4444-8444-444444444444")
MODEL_VERSION_ID = uuid.UUID("55555555-5555-4555-8555-555555555555")
PRIVATE_MODEL = "openai/nexus-qwen3-1.7b-extract"


@dataclass(slots=True)
class _Document:
    org_id: uuid.UUID | None
    doc_type: str = "contract"


@dataclass(slots=True)
class _Context:
    document: _Document
    pages: dict[int, str]
    page_info: dict[int, private_repo.PageInfo]
    sections: list[Any] = field(default_factory=list)
    tables: list[Any] = field(default_factory=list)


@dataclass(slots=True)
class _RepoState:
    written: list[Any] = field(default_factory=list)
    finishes: list[dict[str, Any]] = field(default_factory=list)
    retires: list[dict[str, Any]] = field(default_factory=list)
    started: dict[str, Any] = field(default_factory=dict)


CONTRACT_PAGE = (
    "合同编号：HT-2024-001\n"
    "甲方（卖方）：发行人甲股份有限公司\n"
    "乙方（买方）：深圳市乙材料有限公司\n"
    "标的：碳化硅衬底\n"
    "单价：人民币1,200.00元/片\n"
    "结算方式：银行转账\n"
    "信用期：90天\n"
    "交付方式：送货上门\n"
    "签署日期：2024年3月15日\n"
    "签署人：张伟"
)

CONTRACT_PAYLOAD: dict[str, Any] = {
    "counterparty_name": "深圳市乙材料有限公司",
    "subject": "碳化硅衬底",
    "unit_price": {
        "value": "1200.00",
        "currency": "CNY",
        "unit_text": "元",
        "raw_text": "1,200.00元/片",
    },
    "settlement": "银行转账",
    "credit_days": 90,
    "delivery": "送货上门",
    "signed_on": "2024-03-15",
    "signatory": "张伟",
}

VISIT_PAGE_1 = (
    "走访时间：2024年5月8日。走访地点：深圳市南山区科技园。"
    "受访人：李强，职务：采购总监。"
    "受访人陈述：公司与发行人合作多年，采购价格公允。"
)
VISIT_PAGE_2 = (
    "走访时间：2024年6月11日。走访地点：东莞市松山湖。"
    "受访人：王芳，职务：财务经理。"
    "受访人陈述：双方交易均按合同执行。"
)

CONFIRMATION_PAGE = (
    "企业询证函\n"
    "致：深圳市乙材料有限公司\n"
    "询证事项：应收账款余额\n"
    "截至2024年12月31日，贵公司欠款人民币2,500,000.00元。\n"
    "回函结论：存在差异，其中1,200,000.00元已于2024年12月30日支付。"
)

THREE_CONTRACTS_PAGE = (
    "合同一\n乙方（买方）：深圳市乙材料有限公司\n标的：碳化硅衬底\n签署日期：2024年3月15日\n"
    "合同二\n乙方（买方）：深圳市乙材料有限公司\n标的：碳化硅外延片\n签署日期：2024年4月20日\n"
    "合同三\n乙方（买方）：深圳市乙材料有限公司\n标的：石墨件\n签署日期：2024年5月10日"
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Any:
    """No pg, no Redis breaker, no DB data_class lookup, no real Langfuse."""
    monkeypatch.setattr(tasks_private, "session_scope", lambda scope: nullcontext(None))
    monkeypatch.setattr(common_tasks, "begin", lambda **kwargs: None)
    monkeypatch.setattr(common_tasks, "finish", lambda *, task_key, result: result)
    monkeypatch.setattr("nexus_common.llm._call_through_breaker", lambda name, fn: fn())
    monkeypatch.setattr("nexus_common.llm._send_langfuse", lambda payload: None)
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: False)
    monkeypatch.setattr("nexus_common.llm._local_model_required", lambda: False)
    set_document_org_lookup(lambda document_id: ORG_ID)
    yield
    set_document_org_lookup(None)


def _setup_repo(
    monkeypatch: pytest.MonkeyPatch,
    context: _Context,
    *,
    document: _Document | None = None,
) -> _RepoState:
    state = _RepoState()

    def start_run(session: Any, **values: Any) -> SimpleNamespace:
        state.started = values
        return SimpleNamespace(id=RUN_ID)

    def finish_run(session: Any, **values: Any) -> None:
        state.finishes.append(values)

    def retire(session: Any, **values: Any) -> None:
        state.retires.append(values)

    def write(session: Any, **values: Any) -> list[SimpleNamespace]:
        facts = values["facts"]
        state.written.extend(facts)
        return [SimpleNamespace(verify_status=fact.verify_status, conflict=fact.conflict) for fact in facts]

    monkeypatch.setattr(
        private_repo, "get_document", lambda session, document_id: document or context.document
    )
    monkeypatch.setattr(private_repo, "load_context", lambda session, document_id: context)
    monkeypatch.setattr(private_repo, "local_model_version_id", lambda session, model: MODEL_VERSION_ID)
    monkeypatch.setattr(private_repo, "start_run", start_run)
    monkeypatch.setattr(private_repo, "finish_run", finish_run)
    monkeypatch.setattr(private_repo, "retire_other_facts", retire)
    monkeypatch.setattr(private_repo, "write_facts", write)
    return state


def _run(doc_type: str) -> dict[str, Any]:
    return tasks_private.extract_private_document(
        org_id=ORG_ID,
        project_id=PROJECT_ID,
        run_no=1,
        document_id=DOC_ID,
        doc_type=doc_type,
    )


def _fact(
    kind: str, payload: dict[str, Any], quote: str, page: int, *, page_end: int | None = None
) -> dict[str, Any]:
    return {
        "kind": kind,
        "payload": payload,
        "quote": quote,
        "page_start": page,
        "page_end": page if page_end is None else page_end,
    }


# --------------------------------------------------------------------- registration
def test_private_task_is_registered_with_contract_name() -> None:
    assert "extract.extract_private_document" in app.tasks


# --------------------------------------------------------------------- AC1
def test_contract_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1：文本层合同 → contract_term，payload 过 schema，关键字段与金标准一致。"""
    context = _Context(
        document=_Document(ORG_ID, "contract"),
        pages={1: CONTRACT_PAGE},
        page_info={1: private_repo.PageInfo(ocr=False, low_confidence=False)},
    )
    state = _setup_repo(monkeypatch, context)

    with FakeLLM.installed() as fake:
        fake.add(
            "extract",
            {"facts": [_fact("contract_term", CONTRACT_PAYLOAD, "乙方（买方）：深圳市乙材料有限公司", 1)]},
        )
        result = _run("contract")

    assert len(state.written) == 1
    fact = state.written[0]
    assert fact.kind == "contract_term"
    jsonschema.validate(instance=fact.payload, schema=contracts.payload_schema("contract_term"))
    assert fact.payload["counterparty_name"] == "深圳市乙材料有限公司"
    assert fact.payload["subject"] == "碳化硅衬底"
    assert fact.payload["credit_days"] == 90
    assert fact.payload["signed_on"] == "2024-03-15"
    assert fact.verify_status == "verified"

    assert result["document_id"] == str(DOC_ID)
    assert result["facts_total"] == 1
    assert result["facts_verified"] == 1
    assert result["facts_fuzzy"] == 0
    assert result["facts_unverified"] == 0
    assert result["runs"] == 1
    # extraction_runs.model_version_id 取本地模型（routes.yaml extract/private）。
    assert state.started["model_version_id"] == MODEL_VERSION_ID
    assert state.started["fact_kind"] == "contract_term"
    assert fake.calls[0]["model"] == PRIVATE_MODEL
    assert state.finishes[-1]["status"] == "succeeded"


# --------------------------------------------------------------------- AC2
def test_visit_scanned_fuzzy(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2：扫描版走访记录，相似度 ≥ 0.90 → verified_fuzzy；< 0.90 → unverified。"""
    context = _Context(
        document=_Document(ORG_ID, "visit_record"),
        pages={1: VISIT_PAGE_1, 2: VISIT_PAGE_2},
        page_info={
            1: private_repo.PageInfo(ocr=True, low_confidence=False, ocr_confidence=Decimal("0.95")),
            2: private_repo.PageInfo(ocr=True, low_confidence=False, ocr_confidence=Decimal("0.95")),
        },
    )
    state = _setup_repo(monkeypatch, context)

    fuzzy_quote = (
        "走访时间：2024年5月8日。走访地点：深圳市南山区科技园。"
        "受访人：李强，职务：采购总监。受访人陈述：公司与发行人合作多年，采购价格合理。"
    )
    with FakeLLM.installed() as fake:
        fake.add(
            "extract",
            {
                "facts": [
                    _fact(
                        "visit_record",
                        {
                            "visited_on": "2024-05-08",
                            "address": "深圳市南山区科技园",
                            "interviewee_name": "李强",
                            "interviewee_title": "采购总监",
                            "org_name": "深圳市乙材料有限公司",
                            "statements": ["公司与发行人合作多年，采购价格公允。"],
                        },
                        fuzzy_quote,
                        1,
                    ),
                    _fact(
                        "visit_record",
                        {
                            "visited_on": "2024-06-11",
                            "address": "东莞市松山湖",
                            "interviewee_name": "王芳",
                            "interviewee_title": "财务经理",
                            "org_name": "深圳市丙贸易有限公司",
                            "statements": ["双方交易均按合同执行。"],
                        },
                        "公司不存在任何关联关系",
                        2,
                    ),
                ]
            },
        )
        result = _run("visit_record")

    by_page = {fact.page_start: fact for fact in state.written}
    assert len(by_page) == 2
    assert by_page[1].verify_status == "verified_fuzzy"
    assert by_page[1].similarity is not None
    assert by_page[1].similarity >= 0.90
    assert by_page[2].verify_status == "unverified"
    assert by_page[2].similarity is None
    assert result["facts_total"] == 2
    assert result["facts_fuzzy"] == 1
    assert result["facts_unverified"] == 1
    assert result["facts_verified"] == 0


# --------------------------------------------------------------------- AC3
def test_confirmation_reply_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3：函证 PDF → confirmation，reply_status 与 exception_text 正确。"""
    context = _Context(
        document=_Document(ORG_ID, "confirmation"),
        pages={1: CONFIRMATION_PAGE},
        page_info={1: private_repo.PageInfo(ocr=False, low_confidence=False)},
    )
    state = _setup_repo(monkeypatch, context)

    payload = {
        "confirmee_name": "深圳市乙材料有限公司",
        "confirmation_type": "balance",
        "amount": {"value": "2500000.00", "currency": "CNY", "unit_text": "元"},
        "as_of": "2024-12-31",
        "reply_status": "exception",
        "exception_text": "其中1,200,000.00元已于2024年12月30日支付。",
        "sender_name": "深圳市乙材料有限公司",
    }
    with FakeLLM.installed() as fake:
        fake.add(
            "extract",
            {
                "facts": [
                    _fact(
                        "confirmation",
                        payload,
                        "回函结论：存在差异，其中1,200,000.00元已于2024年12月30日支付。",
                        1,
                    )
                ]
            },
        )
        result = _run("confirmation")

    assert len(state.written) == 1
    fact = state.written[0]
    assert fact.kind == "confirmation"
    jsonschema.validate(instance=fact.payload, schema=contracts.payload_schema("confirmation"))
    assert fact.payload["reply_status"] == "exception"
    assert fact.payload["exception_text"] == "其中1,200,000.00元已于2024年12月30日支付。"
    assert result["facts_total"] == 1
    assert result["facts_verified"] == 1


# --------------------------------------------------------------------- AC4
def test_local_unavailable_no_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC4：本地模型不可用 → LOCAL_MODEL_UNAVAILABLE，绝不请求 DeepSeek。"""
    context = _Context(
        document=_Document(ORG_ID, "contract"),
        pages={1: CONTRACT_PAGE},
        page_info={1: private_repo.PageInfo(ocr=False, low_confidence=False)},
    )
    state = _setup_repo(monkeypatch, context)

    breakers: list[str] = []

    def breaker(name: str, fn: Any) -> Any:
        breakers.append(name)
        if name == "vllm":
            raise ConnectionError("vllm is down")
        return fn()

    monkeypatch.setattr("nexus_common.llm._call_through_breaker", breaker)

    with FakeLLM.installed() as fake:
        fake.add("extract", {"facts": [_fact("contract_term", CONTRACT_PAYLOAD, "标的：碳化硅衬底", 1)]})
        with pytest.raises(NexusError) as exc_info:
            _run("contract")

    assert exc_info.value.code == "LOCAL_MODEL_UNAVAILABLE"
    assert breakers == ["vllm"]
    assert fake.calls == []
    assert state.written == []
    assert state.finishes[-1]["status"] == "failed"


# --------------------------------------------------------------------- edge cases
def test_contract_without_signed_on_omits_the_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """edge case：合同缺签署日期 → 该字段缺省，不编造，其它字段照常。"""
    context = _Context(
        document=_Document(ORG_ID, "contract"),
        pages={1: CONTRACT_PAGE},
        page_info={1: private_repo.PageInfo(ocr=False, low_confidence=False)},
    )
    state = _setup_repo(monkeypatch, context)
    payload = {name: value for name, value in CONTRACT_PAYLOAD.items() if name != "signed_on"}

    with FakeLLM.installed() as fake:
        fake.add(
            "extract",
            {"facts": [_fact("contract_term", payload, "乙方（买方）：深圳市乙材料有限公司", 1)]},
        )
        result = _run("contract")

    assert len(state.written) == 1
    assert "signed_on" not in state.written[0].payload
    assert state.written[0].payload["counterparty_name"] == "深圳市乙材料有限公司"
    assert state.written[0].payload["credit_days"] == 90
    assert result["facts_total"] == 1


def test_three_contracts_on_one_page_produce_three_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    """edge case：一页 3 份合同 → 按最小可信单元切分，每份一条事实。"""
    context = _Context(
        document=_Document(ORG_ID, "contract"),
        pages={1: THREE_CONTRACTS_PAGE},
        page_info={1: private_repo.PageInfo(ocr=False, low_confidence=False)},
    )
    state = _setup_repo(monkeypatch, context)
    base = {"counterparty_name": "深圳市乙材料有限公司", "settlement": "银行转账"}
    facts = [
        _fact(
            "contract_term",
            {**base, "subject": "碳化硅衬底", "signed_on": "2024-03-15"},
            "标的：碳化硅衬底",
            1,
        ),
        _fact(
            "contract_term",
            {**base, "subject": "碳化硅外延片", "signed_on": "2024-04-20"},
            "标的：碳化硅外延片",
            1,
        ),
        _fact("contract_term", {**base, "subject": "石墨件", "signed_on": "2024-05-10"}, "标的：石墨件", 1),
    ]

    with FakeLLM.installed() as fake:
        fake.add("extract", {"facts": facts})
        result = _run("contract")

    assert len(state.written) == 3
    assert result["facts_total"] == 3
    assert {fact.payload["subject"] for fact in state.written} == {"碳化硅衬底", "碳化硅外延片", "石墨件"}
    assert {fact.payload["signed_on"] for fact in state.written} == {"2024-03-15", "2024-04-20", "2024-05-10"}


@pytest.mark.parametrize(
    "page_info",
    [
        private_repo.PageInfo(ocr=True, low_confidence=False, ocr_confidence=Decimal("0.79")),
        private_repo.PageInfo(ocr=True, low_confidence=True, ocr_confidence=Decimal("0.95")),
    ],
    ids=["confidence-below-0.80", "page-flagged-low-confidence"],
)
def test_low_confidence_ocr_fact_is_stored_but_unverified(
    monkeypatch: pytest.MonkeyPatch, page_info: private_repo.PageInfo
) -> None:
    """edge case：OCR 低置信度页（< 0.80）的事实照常落库但标 unverified，不参与规则。"""
    context = _Context(
        document=_Document(ORG_ID, "contract"),
        pages={1: CONTRACT_PAGE},
        page_info={1: page_info},
    )
    state = _setup_repo(monkeypatch, context)

    with FakeLLM.installed() as fake:
        fake.add(
            "extract",
            {"facts": [_fact("contract_term", CONTRACT_PAYLOAD, "乙方（买方）：深圳市乙材料有限公司", 1)]},
        )
        result = _run("contract")

    assert len(state.written) == 1
    assert state.written[0].verify_status == "unverified"
    assert state.written[0].similarity is None
    assert result["facts_total"] == 1
    assert result["facts_unverified"] == 1
    assert state.finishes[-1]["status"] == "succeeded"


def test_empty_result_succeeds_with_zero_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    """edge case：抽取结果为空 → extraction_runs succeeded 且 facts_total=0（不是失败）。"""
    context = _Context(
        document=_Document(ORG_ID, "contract"),
        pages={1: CONTRACT_PAGE},
        page_info={1: private_repo.PageInfo(ocr=False, low_confidence=False)},
    )
    state = _setup_repo(monkeypatch, context)

    with FakeLLM.installed() as fake:
        fake.add("extract", {"facts": []})
        result = _run("contract")

    assert result["facts_total"] == 0
    assert result["facts_verified"] == 0
    assert result["runs"] == 1
    assert state.written == []
    assert state.finishes[-1]["status"] == "succeeded"
    assert state.finishes[-1]["chunk_count"] >= 1


def test_public_document_is_rejected_instead_of_using_platform_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """私有抽取只允许本机构文档；公开文档不得走 session_scope(None) 写事实。"""
    context = _Context(
        document=_Document(None, "contract"),
        pages={1: CONTRACT_PAGE},
        page_info={1: private_repo.PageInfo(ocr=False, low_confidence=False)},
    )
    state = _setup_repo(monkeypatch, context, document=_Document(None, "contract"))

    with pytest.raises(NexusError) as exc_info:
        _run("contract")

    assert exc_info.value.code == "DOCUMENT_NOT_FOUND"
    assert state.started == {}
    assert state.written == []


def test_private_extraction_rejects_missing_parsed_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    context = _Context(document=_Document(org_id=ORG_ID), pages={}, page_info={})
    state = _setup_repo(monkeypatch, context)
    with pytest.raises(NexusError):
        _run("contract")
    assert not state.started
