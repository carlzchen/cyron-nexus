"""港股事实抽取（T66）：章节路由、三类事实、多角色合并、引用校验与 HK-05 披露基准。"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

import jsonschema
import pytest

from nexus_common import degrade
from nexus_common.llm import FakeLLM, set_document_org_lookup
from nexus_extract_worker.repo import contracts
from nexus_extract_worker.service import hk_extract
from nexus_extract_worker.service.hk_extract import (
    DISCLOSURE_BASIS_STATUSES,
    HK_FACT_KINDS,
    KIND_BY_SECTION,
    ROLE_PRECEDENCE,
    HkFact,
    HkQuote,
    build_messages,
    disclosure_basis,
    extract_hk_chunks,
    extract_hk_facts,
    fact_kind_for_section,
    hk_merge_key,
    merge_hk_facts,
    plan_hk_chunks,
    prompt_text,
    routed_section_kind,
)

_DOC = uuid.UUID("0f0e0d0c-0b0a-4908-8706-050403020100")
_ORG = uuid.UUID("11111111-2222-4333-8444-555555555555")
_OFFERING = "華明電力裝備股份有限公司 全球發售"


@dataclass(frozen=True)
class _Section:
    ordinal: int
    kind: str
    start_page: int
    end_page: int
    title: str = ""
    path: str = ""


@pytest.fixture(autouse=True)
def _isolated_llm(monkeypatch: pytest.MonkeyPatch) -> Any:
    """No Redis breaker; degradation notes are local; public documents by default."""
    monkeypatch.setattr("nexus_common.llm._call_through_breaker", lambda name, fn: fn())
    monkeypatch.setattr(degrade, "note", lambda level, reason: None)
    set_document_org_lookup(lambda document_id: None)
    yield
    set_document_org_lookup(None)


# --- 港股页面样例（spec 14.2 / 14.3 的真实披露口径）---------------------------------------------

_CONNECTED_PAGE = (
    "關連交易\n\n"
    "截至最後實際可行日期，本集團與下列關連人士進行了以下交易：\n\n"
    "1. 本公司向華明貿易有限公司銷售LED燈具，截至2023年12月31日止年度金額為1,200千港元。\n\n"
    "2. 本公司向華明貿易有限公司採購原材料，截至2024年12月31日止年度金額為800千港元。\n\n"
    "3. 本公司向華明置業有限公司租賃辦公室，截至2024年12月31日止年度金額為300千港元，"
    "根據上市規則第14A.31條獲豁免遵守申報及公告規定。"
)


def _connected_items() -> list[dict[str, Any]]:
    """3 笔交易，其中租赁一笔带 14A.31 豁免条款。"""
    return [
        {
            "kind": "connected_transaction",
            "payload": {
                "counterparty_name": "華明貿易有限公司",
                "transaction_type": "sale_of_goods",
                "period_text": "截至2023年12月31日止年度",
                "amount": {
                    "value": "1200000",
                    "currency": "HKD",
                    "unit_text": "千港元",
                    "raw_text": "1,200千港元",
                },
                "continuing": True,
            },
            "quote": "本公司向華明貿易有限公司銷售LED燈具，截至2023年12月31日止年度金額為1,200千港元。",
            "page_start": 210,
            "page_end": 210,
        },
        {
            "kind": "connected_transaction",
            "payload": {
                "counterparty_name": "華明貿易有限公司",
                "transaction_type": "purchase_of_goods",
                "period_text": "截至2024年12月31日止年度",
                "amount": {
                    "value": "800000",
                    "currency": "HKD",
                    "unit_text": "千港元",
                    "raw_text": "800千港元",
                },
                "continuing": True,
            },
            "quote": "本公司向華明貿易有限公司採購原材料，截至2024年12月31日止年度金額為800千港元。",
            "page_start": 210,
            "page_end": 210,
        },
        {
            "kind": "connected_transaction",
            "payload": {
                "counterparty_name": "華明置業有限公司",
                "transaction_type": "lease",
                "period_text": "截至2024年12月31日止年度",
                "amount": {
                    "value": "300000",
                    "currency": "HKD",
                    "unit_text": "千港元",
                    "raw_text": "300千港元",
                },
                "listed_rules_ref": "14A.31",
                "continuing": False,
            },
            "quote": (
                "本公司向華明置業有限公司租賃辦公室，截至2024年12月31日止年度金額為300千港元，"
                "根據上市規則第14A.31條獲豁免遵守申報及公告規定。"
            ),
            "page_start": 210,
            "page_end": 210,
        },
    ]


_CORNERSTONE_PAGE = (
    "基石投資者\n\n"
    "本公司已與下列基石投資者訂立基石投資協議：\n\n"
    "1. 高瓴資本管理有限公司認購金額為120,000,000港元。\n\n"
    "2. 新加坡政府投資公司認購金額為80,000,000港元。"
)


def _cornerstone_items() -> list[dict[str, Any]]:
    return [
        {
            "kind": "cornerstone_investor",
            "payload": {
                "investor_name": "高瓴資本管理有限公司",
                "amount": {
                    "value": "120000000",
                    "currency": "HKD",
                    "unit_text": "港元",
                    "raw_text": "120,000,000港元",
                },
                "independence_statement": "獨立於本公司及其關連人士",
            },
            "quote": "高瓴資本管理有限公司認購金額為120,000,000港元。",
            "page_start": 300,
            "page_end": 300,
        },
        {
            "kind": "cornerstone_investor",
            "payload": {
                "investor_name": "新加坡政府投資公司",
                "amount": {
                    "value": "80000000",
                    "currency": "HKD",
                    "unit_text": "港元",
                    "raw_text": "80,000,000港元",
                },
            },
            "quote": "新加坡政府投資公司認購金額為80,000,000港元。",
            "page_start": 300,
            "page_end": 300,
        },
    ]


_UNDERWRITER_PAGE = (
    "包銷\n\n"
    "保薦人：中信證券（香港）有限公司\n\n"
    "整體協調人：中信證券（香港）有限公司、摩根士丹利亞洲有限公司\n\n"
    "帳簿管理人：摩根士丹利亞洲有限公司\n\n"
    "牽頭經辦人：中金香港證券有限公司"
)


def _underwriter_items() -> list[dict[str, Any]]:
    """同一机构多角色：中信既是保荐人又是整体协调人，摩根既是整体协调人又是账簿管理人。"""
    return [
        {
            "kind": "underwriter",
            "payload": {
                "institution_name": "中信證券（香港）有限公司",
                "role": "sponsor",
                "offering_name": _OFFERING,
            },
            "quote": "保薦人：中信證券（香港）有限公司",
            "page_start": 400,
            "page_end": 400,
        },
        {
            "kind": "underwriter",
            "payload": {
                "institution_name": "中信證券（香港）有限公司",
                "role": "overall_coordinator",
                "offering_name": _OFFERING,
            },
            "quote": "整體協調人：中信證券（香港）有限公司、摩根士丹利亞洲有限公司",
            "page_start": 400,
            "page_end": 400,
        },
        {
            "kind": "underwriter",
            "payload": {
                "institution_name": "摩根士丹利亞洲有限公司",
                "role": "overall_coordinator",
                "offering_name": _OFFERING,
            },
            "quote": "整體協調人：中信證券（香港）有限公司、摩根士丹利亞洲有限公司",
            "page_start": 400,
            "page_end": 400,
        },
        {
            "kind": "underwriter",
            "payload": {
                "institution_name": "摩根士丹利亞洲有限公司",
                "role": "bookrunner",
                "offering_name": _OFFERING,
            },
            "quote": "帳簿管理人：摩根士丹利亞洲有限公司",
            "page_start": 400,
            "page_end": 400,
        },
        {
            "kind": "underwriter",
            "payload": {
                "institution_name": "中金香港證券有限公司",
                "role": "lead_manager",
                "offering_name": _OFFERING,
            },
            "quote": "牽頭經辦人：中金香港證券有限公司",
            "page_start": 400,
            "page_end": 400,
        },
    ]


def _completer(
    responses: dict[str, dict[str, Any]],
    calls: list[tuple[str, list[dict[str, str]]]] | None = None,
) -> Any:
    """一个只按 kind 返回预设响应的假模型；记录调用便于断言路由。"""

    def complete(kind: str, messages: list[dict[str, str]]) -> dict[str, Any]:
        if calls is not None:
            calls.append((kind, messages))
        return responses.get(kind, {"facts": []})

    return complete


_KIND_FOR_FACT = {fact_kind: section_kind for section_kind, fact_kind in KIND_BY_SECTION.items()}


def _run(
    kind: str,
    page_no: int,
    page_text: str,
    *,
    title: str,
    items: list[dict[str, Any]],
    section_kind: str | None = None,
    calls: list[tuple[str, list[dict[str, str]]]] | None = None,
) -> Any:
    """单个章节 → extract_hk_facts 的快捷入口。"""
    section = _Section(
        ordinal=1,
        kind=section_kind or _KIND_FOR_FACT[kind],
        start_page=page_no,
        end_page=page_no,
        title=title,
    )
    return extract_hk_facts(
        sections=[section],
        pages={page_no: page_text},
        tables=[],
        document_id=_DOC,
        complete=_completer({kind: {"facts": items}}, calls),
    )


# --- AC1：關連交易章节 ----------------------------------------------------------------------------


def test_connected_transactions_three_rows() -> None:
    """AC1：3 笔交易 → 3 条 connected_transaction，payload 过 schema，豁免条款与 continuing 正确。"""
    result = _run(
        "connected_transaction",
        210,
        _CONNECTED_PAGE,
        section_kind="other",  # 繁体「關連交易」在 parse-worker 里落到 other，按标题兜底路由
        title="關連交易",
        items=_connected_items(),
    )

    assert result.facts_by_kind == {"connected_transaction": 3}
    assert result.chunks_by_kind == {
        "cornerstone_investor": 0,
        "connected_transaction": 1,
        "underwriter": 0,
    }

    for fact in result.facts:
        assert fact.kind == "connected_transaction"
        jsonschema.validate(instance=fact.payload, schema=contracts.payload_schema("connected_transaction"))
        assert fact.verify_status == "verified"

    exempt = next(f for f in result.facts if f.payload["counterparty_name"] == "華明置業有限公司")
    assert exempt.payload["listed_rules_ref"] == "14A.31"
    assert exempt.payload["continuing"] is False

    trading = [f for f in result.facts if f.payload["counterparty_name"] == "華明貿易有限公司"]
    assert {f.payload["transaction_type"] for f in trading} == {"sale_of_goods", "purchase_of_goods"}
    assert all(f.payload["continuing"] is True for f in trading)
    assert {f.payload["period_text"] for f in result.facts} == {
        "截至2023年12月31日止年度",
        "截至2024年12月31日止年度",
    }


def test_connected_transaction_annual_cap_is_kept() -> None:
    """年度上限是 HK-05 比对的关键字段：原文给了就必须留在 payload 里。"""
    item = {
        "kind": "connected_transaction",
        "payload": {
            "counterparty_name": "華明貿易有限公司",
            "transaction_type": "sale_of_goods",
            "period_text": "2023、2024 及截至最後實際可行日期",
            "annual_cap": {
                "value": "50000000",
                "currency": "HKD",
                "unit_text": "千港元",
                "raw_text": "50,000千港元",
            },
            "continuing": True,
        },
        "quote": "本公司向華明貿易有限公司銷售LED燈具，截至2023年12月31日止年度金額為1,200千港元。",
        "page_start": 210,
        "page_end": 210,
    }

    result = _run(
        "connected_transaction",
        210,
        _CONNECTED_PAGE,
        section_kind="other",
        title="關連交易",
        items=[item],
    )

    assert len(result.facts) == 1
    assert result.facts[0].payload["annual_cap"]["value"] == "50000000"
    jsonschema.validate(
        instance=result.facts[0].payload,
        schema=contracts.payload_schema("connected_transaction"),
    )


# --- AC2：基石投資者 ------------------------------------------------------------------------------


def test_cornerstone_investors() -> None:
    """AC2：每个基石投资者一条，investor_name 与金额正确。"""
    result = _run(
        "cornerstone_investor",
        300,
        _CORNERSTONE_PAGE,
        title="基石投資者",
        items=_cornerstone_items(),
    )

    assert result.facts_by_kind == {"cornerstone_investor": 2}
    by_name = {fact.payload["investor_name"]: fact for fact in result.facts}
    assert set(by_name) == {"高瓴資本管理有限公司", "新加坡政府投資公司"}

    gaoling = by_name["高瓴資本管理有限公司"].payload["amount"]
    gic = by_name["新加坡政府投資公司"].payload["amount"]
    assert (gaoling["value"], gaoling["currency"], gaoling["unit_text"]) == (
        "120000000",
        "HKD",
        "港元",
    )
    assert (gic["value"], gic["currency"], gic["unit_text"]) == ("80000000", "HKD", "港元")
    assert all(fact.verify_status == "verified" for fact in result.facts)


# --- AC3：承销团（角色、合并、不重复）------------------------------------------------------------


def test_underwriter_roles_merged() -> None:
    """AC3 + 边界：同一机构多角色合并成一条，保荐人与整体协调人分别成条。"""
    result = _run(
        "underwriter",
        400,
        _UNDERWRITER_PAGE,
        title="包銷",
        items=_underwriter_items(),
    )

    assert result.facts_by_kind == {"underwriter": 3}, "同一机构多角色不能拆成多条"
    by_name = {fact.payload["institution_name"]: fact for fact in result.facts}
    assert set(by_name) == {"中信證券（香港）有限公司", "摩根士丹利亞洲有限公司", "中金香港證券有限公司"}

    citic = by_name["中信證券（香港）有限公司"]
    assert citic.roles == ("sponsor", "overall_coordinator")
    assert citic.payload["role"] == "sponsor", "契约的 role 是单值，取最高级别角色"
    assert len(citic.quotes) == 2, "两处角色披露的引用都要保留"

    morgan = by_name["摩根士丹利亞洲有限公司"]
    assert morgan.roles == ("overall_coordinator", "bookrunner")
    assert morgan.payload["role"] == "overall_coordinator"

    assert by_name["中金香港證券有限公司"].roles == ("lead_manager",)

    for fact in result.facts:
        assert fact.payload["role"] in ROLE_PRECEDENCE
        assert fact.payload["offering_name"] == _OFFERING
        jsonschema.validate(instance=fact.payload, schema=contracts.payload_schema("underwriter"))


def test_sponsor_and_overall_coordinator_are_separate_facts() -> None:
    """AC3：保荐人与整体协调人（不同机构）分别成条。"""
    page = "保薦人：中信證券（香港）有限公司\n\n整體協調人：摩根士丹利亞洲有限公司"
    items = [
        {
            "kind": "underwriter",
            "payload": {
                "institution_name": "中信證券（香港）有限公司",
                "role": "sponsor",
                "offering_name": _OFFERING,
            },
            "quote": "保薦人：中信證券（香港）有限公司",
            "page_start": 401,
            "page_end": 401,
        },
        {
            "kind": "underwriter",
            "payload": {
                "institution_name": "摩根士丹利亞洲有限公司",
                "role": "overall_coordinator",
                "offering_name": _OFFERING,
            },
            "quote": "整體協調人：摩根士丹利亞洲有限公司",
            "page_start": 401,
            "page_end": 401,
        },
    ]

    result = _run("underwriter", 401, page, title="整體協調人", items=items)

    assert result.facts_by_kind == {"underwriter": 2}
    assert {fact.payload["role"] for fact in result.facts} == {"sponsor", "overall_coordinator"}


# --- AC4：引用校验 --------------------------------------------------------------------------------


def test_unverified_quote_is_kept_but_excluded_from_the_disclosure_basis() -> None:
    """AC4：引用在页面文本里找不到 → unverified，仍返回但不参与规则（HK-05 只认 verified/fuzzy）。"""
    items = [_connected_items()[0], {**_connected_items()[2], "quote": "本章節並未披露任何關連交易。"}]

    result = _run(
        "connected_transaction",
        210,
        _CONNECTED_PAGE,
        section_kind="other",
        title="關連交易",
        items=items,
    )

    assert len(result.facts) == 2
    verified = next(f for f in result.facts if f.payload["counterparty_name"] == "華明貿易有限公司")
    unverified = next(f for f in result.facts if f.payload["counterparty_name"] == "華明置業有限公司")

    assert verified.verify_status == "verified"
    assert unverified.verify_status == "unverified"
    assert unverified.similarity is None
    assert unverified.participates_in_rules is False

    assert disclosure_basis(result.facts) == [verified]
    assert result.facts_unverified == 1
    assert result.facts_verified == 1
    assert DISCLOSURE_BASIS_STATUSES == {"verified", "verified_fuzzy"}


def test_scan_page_quote_can_be_verified_fuzzy() -> None:
    """扫描件（OCR 页）逐字不通过但相似度 ≥ 0.90 → verified_fuzzy，可参与规则。"""
    page = _CONNECTED_PAGE.replace("銷售LED燈具", "銷售LED燈某")
    item = _connected_items()[0]

    section = _Section(ordinal=1, kind="other", start_page=210, end_page=210, title="關連交易")
    result = extract_hk_facts(
        sections=[section],
        pages={210: page},
        tables=[],
        document_id=_DOC,
        ocr_pages={210},
        complete=_completer({"connected_transaction": {"facts": [item]}}),
    )

    assert result.facts[0].verify_status == "verified_fuzzy"
    assert result.facts[0].similarity is not None
    assert disclosure_basis(result.facts) == list(result.facts)


# --- 边界条件 ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "section_kind", "expected_fact_kind"),
    [
        ("關連交易", "other", "connected_transaction"),
        ("第十節 關連交易", "other", "connected_transaction"),
        ("关连交易", "connected_transactions", "connected_transaction"),
        ("持續關連交易", "other", "connected_transaction"),
        ("基石投資者", "other", "cornerstone_investor"),
        ("基石投資者", "cornerstone", "cornerstone_investor"),
        ("基石投资者", "cornerstone", "cornerstone_investor"),
        ("包銷", "other", "underwriter"),
        ("包销", "other", "underwriter"),
        ("整體協調人", "other", "underwriter"),
        ("整体协调人", "other", "underwriter"),
        ("保薦人及整體協調人", "other", "underwriter"),
        ("Underwriters", "other", "underwriter"),
    ],
)
def test_traditional_and_simplified_headings_are_routed(
    title: str, section_kind: str, expected_fact_kind: str
) -> None:
    """边界：繁体（關連交易/基石投資者/包銷）与简体混排都要能路由。"""
    section = _Section(ordinal=0, kind=section_kind, start_page=1, end_page=1, title=title)

    assert fact_kind_for_section(section) == expected_fact_kind
    assert routed_section_kind(section) == _KIND_FOR_FACT[expected_fact_kind]

    chunks = plan_hk_chunks([section], {1: "本章節披露如下。"}, [])
    assert chunks, "路由命中的章节必须产出切片"
    assert {fact_kind_for_section(section) for _ in chunks} == {expected_fact_kind}


def test_plan_ignores_a_share_section_kinds() -> None:
    """边界：A 股章节（股东、关联交易）不参与港股路由。"""
    sections = [
        _Section(ordinal=1, kind="shareholders", start_page=1, end_page=1, title="股本"),
        _Section(ordinal=2, kind="related_transactions", start_page=2, end_page=2, title="关联交易"),
        _Section(ordinal=3, kind="officers", start_page=3, end_page=3, title="董事、监事"),
        _Section(ordinal=4, kind="connected_transactions", start_page=4, end_page=4, title="關連交易"),
    ]

    chunks = plan_hk_chunks(
        sections,
        {1: "股本。", 2: "关联交易。", 3: "董事。", 4: "關連交易。"},
        [],
    )

    assert {chunk.section_ordinal for chunk in chunks} == {4}
    assert [chunk.ordinal for chunk in chunks] == list(range(len(chunks)))


def test_plan_can_be_filtered_by_fact_kind() -> None:
    sections = [
        _Section(ordinal=1, kind="cornerstone", start_page=1, end_page=1, title="基石投資者"),
        _Section(ordinal=2, kind="connected_transactions", start_page=2, end_page=2, title="關連交易"),
        _Section(ordinal=3, kind="other", start_page=3, end_page=3, title="包銷"),
    ]
    pages = {1: "基石。", 2: "關連交易。", 3: "包銷。"}

    everything = plan_hk_chunks(sections, pages, [])
    only_underwriters = plan_hk_chunks(sections, pages, [], "underwriter")
    only_cornerstone = plan_hk_chunks(sections, pages, [], "cornerstone_investor")

    assert {chunk.section_ordinal for chunk in everything} == {1, 2, 3}
    assert [chunk.section_ordinal for chunk in only_underwriters] == [3]
    assert [chunk.section_ordinal for chunk in only_cornerstone] == [1]
    assert only_underwriters == plan_hk_chunks(sections, pages, [], "underwriting")


def test_no_connected_transaction_chapter_yields_no_facts() -> None:
    """边界：没有「關連交易」章节 → 不产出事实（HK-05 按 treats_missing_chapter 处理，不编造）。"""
    calls: list[tuple[str, list[dict[str, str]]]] = []

    result = extract_hk_facts(
        sections=[_Section(ordinal=1, kind="cornerstone", start_page=300, end_page=300, title="基石投資者")],
        pages={300: _CORNERSTONE_PAGE},
        tables=[],
        document_id=_DOC,
        complete=_completer(
            {
                "cornerstone_investor": {"facts": _cornerstone_items()},
                "connected_transaction": {"facts": _connected_items()},
            },
            calls,
        ),
    )

    assert result.chunks_by_kind["connected_transaction"] == 0
    assert [kind for kind, _ in calls] == ["cornerstone_investor"]
    assert all(fact.kind == "cornerstone_investor" for fact in result.facts)
    assert result.facts_by_kind == {"cornerstone_investor": 2}


def test_five_named_underwriters_become_five_facts() -> None:
    """边界：一段文字里列了 5 家承销商 → 每家具名成条，不合并成一条。"""
    names = ["甲證券有限公司", "乙證券有限公司", "丙證券有限公司", "丁證券有限公司", "戊證券有限公司"]
    page = "包銷商：" + "、".join(names)
    items = [
        {
            "kind": "underwriter",
            "payload": {"institution_name": name, "role": "underwriter", "offering_name": _OFFERING},
            "quote": name,
            "page_start": 410,
            "page_end": 410,
        }
        for name in names
    ]

    result = _run("underwriter", 410, page, section_kind="other", title="包銷", items=items)

    assert result.facts_by_kind == {"underwriter": 5}
    assert {fact.payload["institution_name"] for fact in result.facts} == set(names)
    assert all(fact.payload["role"] == "underwriter" for fact in result.facts)


# --- 合并 / 契约校验 -------------------------------------------------------------------------------


def _hk_fact(
    kind: str,
    payload: dict[str, Any],
    quote: str,
    *,
    page: int = 1,
    role: str | None = None,
) -> HkFact:
    return HkFact(
        kind=kind,
        payload=payload,
        quotes=(HkQuote(quote=quote, page_start=page, page_end=page, verify_status="verified", role=role),),
        merge_key=hk_merge_key(kind, payload),
    )


def test_merge_fills_missing_fields_and_keeps_every_quote() -> None:
    base = {
        "counterparty_name": "華明貿易有限公司",
        "transaction_type": "sale_of_goods",
        "period_text": "截至2023年12月31日止年度",
    }
    first = _hk_fact("connected_transaction", {**base, "continuing": True}, "第一處引用")
    second = _hk_fact(
        "connected_transaction",
        {
            **base,
            "amount": {"value": "1200000", "currency": "HKD", "unit_text": "千港元"},
        },
        "第二處引用",
    )

    merged = merge_hk_facts([first, second])

    assert len(merged) == 1
    assert merged[0].merge_key == first.merge_key
    assert len(merged[0].quotes) == 2
    assert merged[0].payload["continuing"] is True
    assert merged[0].payload["amount"]["value"] == "1200000"


def test_conflicting_annual_caps_keep_both_facts() -> None:
    """spec 11.3.6 / 边界 17：同一 merge_key 取值冲突 → 两条都保留并标 conflict。"""
    identity = {
        "counterparty_name": "華明貿易有限公司",
        "transaction_type": "sale_of_goods",
        "period_text": "截至2023年12月31日止年度",
    }
    left = _hk_fact(
        "connected_transaction",
        {
            **identity,
            "annual_cap": {"value": "50000000", "currency": "HKD", "unit_text": "千港元"},
        },
        "年度上限為50,000千港元。",
    )
    right = _hk_fact(
        "connected_transaction",
        {
            **identity,
            "annual_cap": {"value": "60000000", "currency": "HKD", "unit_text": "千港元"},
        },
        "年度上限為60,000千港元。",
    )

    merged = merge_hk_facts([left, right])

    assert len(merged) == 2
    assert {fact.conflict for fact in merged} == {True}
    assert {fact.payload["annual_cap"]["value"] for fact in merged} == {"50000000", "60000000"}


def test_underwriter_merge_uses_role_precedence() -> None:
    low = _hk_fact(
        "underwriter",
        {"institution_name": "甲證券有限公司", "role": "underwriter", "offering_name": _OFFERING},
        "包銷商：甲證券有限公司",
        role="underwriter",
    )
    high = _hk_fact(
        "underwriter",
        {"institution_name": "甲證券有限公司", "role": "sponsor", "offering_name": _OFFERING},
        "保薦人：甲證券有限公司",
        role="sponsor",
    )

    merged = merge_hk_facts([low, high])

    assert len(merged) == 1
    assert merged[0].payload["role"] == "sponsor"
    assert merged[0].roles == ("sponsor", "underwriter")


def test_invalid_and_mismatched_items_are_dropped() -> None:
    """payload 不合约（缺必填/多字段/角色不在枚举）或页码非法的条目一律丢弃。"""
    good = _connected_items()[0]
    bad_payloads = [
        {**good, "payload": {"counterparty_name": "華明貿易有限公司"}},
        {**good, "payload": {**good["payload"], "role": "sponsor"}},
        {**good, "payload": {**good["payload"], "transaction_type": "sale"}},
        {**good, "payload": {**good["payload"], "period_text": "期" * 300}},
    ]
    bad_items = [
        *bad_payloads,
        {**good, "kind": "cornerstone_investor"},
        {**good, "quote": "   "},
        {**good, "page_start": 0},
        {**good, "page_start": 3, "page_end": 1},
        {**good, "page_start": 3, "page_end": 5},
        {**good, "page_start": True},
    ]

    result = _run(
        "connected_transaction",
        210,
        _CONNECTED_PAGE,
        section_kind="other",
        title="關連交易",
        items=[good, *bad_items],
    )

    assert len(result.facts) == 1
    assert result.facts[0].payload["counterparty_name"] == "華明貿易有限公司"


def test_unknown_fact_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown HK"):
        plan_hk_chunks([], {}, [], "shareholder")
    with pytest.raises(ValueError, match="unknown HK"):
        prompt_text("shareholder")
    with pytest.raises(ValueError, match="unknown HK"):
        hk_merge_key("shareholder", {})
    with pytest.raises(ValueError, match="unknown HK"):
        extract_hk_chunks("shareholder", [], document_id=_DOC)
    with pytest.raises(ValueError, match="budget"):
        plan_hk_chunks([], {}, [], budget=0)
    assert routed_section_kind(_Section(1, "shareholders", 1, 1, "股本")) is None


# --- prompt / complete_json 接线 ------------------------------------------------------------------


@pytest.mark.parametrize("kind", HK_FACT_KINDS)
def test_hk_prompt_v1_exists_and_names_the_fact_kind(kind: str) -> None:
    text = prompt_text(kind)

    assert f'kind = "{kind}"' in text
    assert prompt_text(kind, "v1") == text


def test_missing_prompt_version_raises() -> None:
    with pytest.raises(FileNotFoundError):
        prompt_text("underwriter", "v9")


def test_build_messages_uses_the_hk_prompt_and_slice_pages() -> None:
    section = _Section(ordinal=1, kind="other", start_page=210, end_page=210, title="關連交易")
    chunks = plan_hk_chunks([section], {210: _CONNECTED_PAGE}, [])

    messages = build_messages("connected_transaction", chunks)

    assert messages[0] == {"role": "system", "content": prompt_text("connected_transaction")}
    payload = json.loads(messages[1]["content"])
    assert payload["fact_kind"] == "connected_transaction"
    assert payload["slices"][0]["page_start"] == 210
    assert payload["slices"][0]["page_end"] == 210
    assert "華明貿易有限公司" in payload["slices"][0]["text"]


def test_public_prospectus_goes_through_complete_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公开招股书 → data_class=public：不能落进私有数据的本地模型路由。"""

    def _private_forbidden(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("public prospectus must not use the private route")

    monkeypatch.setattr("nexus_common.llm._complete_private", _private_forbidden)
    section = _Section(ordinal=1, kind="other", start_page=210, end_page=210, title="關連交易")

    with FakeLLM.installed() as fake:
        fake.add("extract", {"facts": _connected_items()})
        result = extract_hk_facts(
            sections=[section],
            pages={210: _CONNECTED_PAGE},
            tables=[],
            document_id=_DOC,
            org_id=_ORG,
        )

    assert result.facts_by_kind == {"connected_transaction": 3}
    assert len(fake.calls) == 1
    assert fake.calls[0]["purpose"] == "extract"
    assert fake.calls[0]["model"] == contracts.extract_route()[0]
    assert prompt_text("connected_transaction") in fake.calls[0]["messages"][0]["content"]


def test_extract_hk_chunks_passes_the_extraction_schema_and_prompt_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def _fake_complete_json(
        purpose: str, messages: list[dict[str, str]], schema: dict[str, Any], **kwargs: Any
    ):
        seen.update({"purpose": purpose, "schema": schema, **kwargs})
        return {"facts": _connected_items()}

    monkeypatch.setattr(hk_extract, "complete_json", _fake_complete_json)
    section = _Section(ordinal=1, kind="other", start_page=210, end_page=210, title="關連交易")
    result = extract_hk_facts(
        sections=[section],
        pages={210: _CONNECTED_PAGE},
        tables=[],
        document_id=_DOC,
        org_id=_ORG,
    )

    assert len(result.facts) == 3
    assert seen["purpose"] == "extract"
    assert seen["prompt_version"] == "v1"
    assert seen["source_document_ids"] == [_DOC]
    assert seen["org_id"] == _ORG
    assert seen["schema"]["title"] == "LLM extraction output"
