"""Synthetic M1 demo documents: a prospectus and one inquiry reply (plan.md T28).

The PDFs are generated with PyMuPDF (no large binary in git) and are deliberately planted with the
relationships that make CN-01, CN-04 and CN-09 fire:

* CN-01: the controlling shareholder ``示例控股`` also holds 60% of the customer/supplier
  ``华信商贸`` - an undisclosed strong path from the issuer side to a counterparty.
* CN-04: ``华信商贸`` is both a top-five customer and a top-five supplier.
* CN-09: the shareholders ``示例控股`` and ``安泰投资`` are linked through the common director
  ``周涛`` (``周涛`` is a director of ``示例控股`` and holds 30% of ``安泰投资``), which the
  prospectus does not disclose. A concert-party fact for ``示例控股``/``华信商贸`` is planted too
  because CN-09 treats ``concert_party`` as data that may legitimately be empty.

The extraction responses below are the FakeLLM answers for the M1 prompt versions; every quote is
an exact substring of the generated page text, so the facts are verified rather than fuzzy.
"""

from __future__ import annotations

from typing import Any

import pymupdf

ISSUER = "示例科技股份有限公司"
CONTROLLING_SHAREHOLDER = "示例控股集团有限公司"
INVESTMENT_PARTNER = "安泰投资合伙企业（有限合伙）"
SHAREHOLDER_DIRECTOR = "周涛"
ISSUER_CFO = "李明"
COUNTERPARTY = "华信商贸有限公司"
CUSTOMER_TWO = "嘉和海产品有限公司"
SUPPLIER_TWO = "环宇物流有限公司"

PROSPECTUS_TITLE = "示例科技股份有限公司招股说明书（申报稿）"
INQUIRY_RESPONSE_TITLE = "第一轮审核问询函的回复"

# --------------------------------------------------------------------------- page text
# One chapter per page: the parser's heading detector turns each page into one section, so the
# extraction chunk for a fact kind contains exactly the page the FakeLLM quote points at.

PAGE_DEFINITIONS = "第一节 释义"
PAGE_SHAREHOLDERS = "第二节 股本及主要股东"
PAGE_OFFICERS = "第三节 董事、监事及高级管理人员"
PAGE_COUNTERPARTIES = "第四节 前五名客户及供应商情况"
PAGE_INQUIRY = "问题1 关于主要客户及关联关系的核查"

S_HOLD_CONTROLLING = f"{CONTROLLING_SHAREHOLDER}持有{ISSUER}45.00%的股份。"
S_HOLD_PARTNER = f"{INVESTMENT_PARTNER}持有{ISSUER}20.00%的股份。"
S_HOLD_DIRECTOR = f"{SHAREHOLDER_DIRECTOR}持有{INVESTMENT_PARTNER}30.00%的股份。"
S_HOLD_COUNTERPARTY = f"{CONTROLLING_SHAREHOLDER}持有{COUNTERPARTY}60.00%的股权。"
S_CONCERT = f"{CONTROLLING_SHAREHOLDER}与{COUNTERPARTY}为一致行动人。"

S_OFFICER_ISSUER = f"{SHAREHOLDER_DIRECTOR}担任{ISSUER}董事。"
S_OFFICER_CONTROLLING = f"{SHAREHOLDER_DIRECTOR}担任{CONTROLLING_SHAREHOLDER}董事。"
S_OFFICER_CFO = f"{ISSUER_CFO}担任{ISSUER}财务总监。"

S_CUSTOMER_ONE = f"2025年，{COUNTERPARTY}为发行人第一大客户，销售占比12.00%。"
S_CUSTOMER_TWO = f"2025年，{CUSTOMER_TWO}为发行人第二大客户，销售占比6.00%。"
S_SUPPLIER_ONE = f"2025年，{COUNTERPARTY}为发行人第一大供应商，采购占比9.00%。"
S_SUPPLIER_TWO = f"2025年，{SUPPLIER_TWO}为发行人第二大供应商，采购占比5.00%。"

S_INQUIRY = f"保荐机构核查后认为，{COUNTERPARTY}与发行人不存在关联关系。"

PROSPECTUS_PAGES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        PAGE_DEFINITIONS,
        (
            "本招股说明书中，除非文义另有所指，下列词语具有如下含义。",
            f"发行人指{ISSUER}。",
            f"示例控股指{CONTROLLING_SHAREHOLDER}。",
        ),
    ),
    (
        PAGE_SHAREHOLDERS,
        (
            "本次发行前，发行人股本结构及主要股东对外投资情况如下。",
            S_HOLD_CONTROLLING,
            S_HOLD_PARTNER,
            S_HOLD_DIRECTOR,
            S_HOLD_COUNTERPARTY,
            S_CONCERT,
        ),
    ),
    (
        PAGE_OFFICERS,
        (
            "发行人董事、监事及高级管理人员情况如下。",
            S_OFFICER_ISSUER,
            S_OFFICER_CONTROLLING,
            S_OFFICER_CFO,
        ),
    ),
    (
        PAGE_COUNTERPARTIES,
        (
            "报告期内，发行人前五名客户及前五名供应商情况如下。",
            S_CUSTOMER_ONE,
            S_CUSTOMER_TWO,
            S_SUPPLIER_ONE,
            S_SUPPLIER_TWO,
        ),
    ),
)

INQUIRY_PAGES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        PAGE_INQUIRY,
        (
            "请保荐机构核查发行人主要客户与发行人及其关联方是否存在关联关系。",
            S_INQUIRY,
        ),
    ),
)


def _render_pdf(pages: tuple[tuple[str, tuple[str, ...]], ...]) -> bytes:
    """Render one chapter per page with a heading the section detector recognises."""
    document = pymupdf.open()
    for title, lines in pages:
        page = document.new_page()
        page.insert_text((72, 72), title, fontsize=16, fontname="china-s")
        for index, line in enumerate(lines):
            page.insert_text((72, 112 + index * 22), line, fontsize=11, fontname="china-s")
    try:
        return document.tobytes()
    finally:
        document.close()


def build_prospectus_pdf() -> bytes:
    """Synthetic prospectus with definitions, shareholders, officers and top-5 counterparties."""
    return _render_pdf(PROSPECTUS_PAGES)


def build_inquiry_response_pdf() -> bytes:
    """Synthetic first-round inquiry reply (one ``问题1`` section -> inquiry_verification facts)."""
    return _render_pdf(INQUIRY_PAGES)


# --------------------------------------------------------------------------- exchange files


def sse_files() -> list[dict[str, Any]]:
    """The two files the mocked SSE listing returns for the demo project."""
    return [
        {
            "title": PROSPECTUS_TITLE,
            "file_type": "I0011",
            "path": "/demo/prospectus.pdf",
            "published_at": "2026-06-01",
        },
        {
            "title": INQUIRY_RESPONSE_TITLE,
            "file_type": "I0021",
            "path": "/demo/inquiry-response-1.pdf",
            "published_at": "2026-08-01",
        },
    ]


def pdf_contents() -> dict[str, bytes]:
    """Download bodies keyed by the relative path used by :func:`sse_files`."""
    return {
        "/demo/prospectus.pdf": build_prospectus_pdf(),
        "/demo/inquiry-response-1.pdf": build_inquiry_response_pdf(),
    }


# --------------------------------------------------------------------------- fake extraction


def _fact(kind: str, payload: dict[str, Any], quote: str, page: int) -> dict[str, Any]:
    return {
        "kind": kind,
        "payload": payload,
        "quote": quote,
        "page_start": page,
        "page_end": page,
    }


def _ratio(value: str, raw_text: str) -> dict[str, str]:
    return {"value": value, "raw_text": raw_text}


def _money(value: str, raw_text: str) -> dict[str, str]:
    return {"value": value, "currency": "CNY", "unit_text": "元", "raw_text": raw_text}


def _shareholder(
    holder: str, holder_type: str, company: str, ratio: dict[str, str], quote: str
) -> dict[str, Any]:
    return _fact(
        "shareholder",
        {
            "holder_name": holder,
            "holder_type": holder_type,
            "company_name": company,
            "ratio": ratio,
            "is_direct": True,
        },
        quote,
        2,
    )


def _officer(
    person: str, company: str, positions: list[str], position_text: str, quote: str
) -> dict[str, Any]:
    return _fact(
        "officer",
        {
            "person_name": person,
            "company_name": company,
            "positions": positions,
            "position_text": position_text,
        },
        quote,
        3,
    )


def _counterparty(kind: str, name: str, rank: int, share: dict[str, str], quote: str) -> dict[str, Any]:
    return _fact(
        kind,
        {
            "counterparty_name": name,
            "year": 2025,
            "rank": rank,
            "amount": _money(
                "12000000" if rank == 1 else "6000000",
                "1,200 万元" if rank == 1 else "600 万元",
            ),
            "share": share,
            "is_natural_person": False,
        },
        quote,
        4,
    )


#: FakeLLM responses keyed by the fact kind in the extraction request.
FAKE_RESPONSES: dict[str, dict[str, Any]] = {
    "shareholder": {
        "facts": [
            _shareholder(
                CONTROLLING_SHAREHOLDER,
                "company",
                ISSUER,
                _ratio("0.45", "45.00%"),
                S_HOLD_CONTROLLING,
            ),
            _shareholder(
                INVESTMENT_PARTNER,
                "partnership",
                ISSUER,
                _ratio("0.2", "20.00%"),
                S_HOLD_PARTNER,
            ),
            _shareholder(
                SHAREHOLDER_DIRECTOR,
                "natural_person",
                INVESTMENT_PARTNER,
                _ratio("0.3", "30.00%"),
                S_HOLD_DIRECTOR,
            ),
            _shareholder(
                CONTROLLING_SHAREHOLDER,
                "company",
                COUNTERPARTY,
                _ratio("0.6", "60.00%"),
                S_HOLD_COUNTERPARTY,
            ),
        ]
    },
    "officer": {
        "facts": [
            _officer(SHAREHOLDER_DIRECTOR, ISSUER, ["director"], "董事", S_OFFICER_ISSUER),
            _officer(
                SHAREHOLDER_DIRECTOR,
                CONTROLLING_SHAREHOLDER,
                ["director"],
                "董事",
                S_OFFICER_CONTROLLING,
            ),
            _officer(ISSUER_CFO, ISSUER, ["cfo"], "财务总监", S_OFFICER_CFO),
        ]
    },
    "concert_party": {
        "facts": [
            _fact(
                "concert_party",
                {
                    "parties": [CONTROLLING_SHAREHOLDER, COUNTERPARTY],
                    "basis_text": "双方签署的一致行动协议",
                },
                S_CONCERT,
                2,
            )
        ]
    },
    "top_customer": {
        "facts": [
            _counterparty("top_customer", COUNTERPARTY, 1, _ratio("0.12", "12.00%"), S_CUSTOMER_ONE),
            _counterparty("top_customer", CUSTOMER_TWO, 2, _ratio("0.06", "6.00%"), S_CUSTOMER_TWO),
        ]
    },
    "top_supplier": {
        "facts": [
            _counterparty("top_supplier", COUNTERPARTY, 1, _ratio("0.09", "9.00%"), S_SUPPLIER_ONE),
            _counterparty("top_supplier", SUPPLIER_TWO, 2, _ratio("0.05", "5.00%"), S_SUPPLIER_TWO),
        ]
    },
    "inquiry_verification": {
        "facts": [
            _fact(
                "inquiry_verification",
                {
                    "round": 1,
                    "question_no": "1",
                    "subject_name": COUNTERPARTY,
                    "topic": "customer",
                    "conclusion": "not_related",
                    "conclusion_text": "保荐机构核查后认为不存在关联关系。",
                    "verifier": "sponsor",
                },
                S_INQUIRY,
                1,
            )
        ]
    },
    # Sections exist for these kinds (definitions/shareholders) but the demo extracts nothing.
    "alias": {"facts": []},
    "voting_proxy": {"facts": []},
    "trust_or_platform": {"facts": []},
}


def register_fake_llm(fake: Any) -> None:
    """Register every canned extraction answer on a ``FakeLLM`` instance.

    The request body contains ``"fact_kind": "<kind>"``, so a registration is only served for the
    matching kind (all document chunks of that kind reuse it).
    """
    for kind, response in FAKE_RESPONSES.items():
        fake.add("extract", response, match=f'"fact_kind": "{kind}"')


__all__ = [
    "CONTROLLING_SHAREHOLDER",
    "COUNTERPARTY",
    "CUSTOMER_TWO",
    "FAKE_RESPONSES",
    "INQUIRY_RESPONSE_TITLE",
    "INVESTMENT_PARTNER",
    "ISSUER",
    "ISSUER_CFO",
    "PROSPECTUS_TITLE",
    "SHAREHOLDER_DIRECTOR",
    "SUPPLIER_TWO",
    "build_inquiry_response_pdf",
    "build_prospectus_pdf",
    "pdf_contents",
    "register_fake_llm",
    "sse_files",
]
