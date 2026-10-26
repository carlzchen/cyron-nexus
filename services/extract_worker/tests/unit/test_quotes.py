"""引用校验（spec 11.2）：AC1–AC4 与规范化边界。"""

from __future__ import annotations

import pytest

from nexus_extract_worker.service.quotes import FUZZY_THRESHOLD, verify_quote

#: 第 12 页原文（100 字），用于构造 OCR 相似度 0.93 的引用。
_OCR_PAGE = (
    "发行人主要从事碳化硅衬底材料的研发生产和销售产品广泛应用于新能源汽车光伏储能轨道交通等领域"
    "报告期内公司营业收入持续增长客户集中度较高前五大客户销售占比分别为百分之三十一和百分之二十九"
    "公司控股股东及实际控制人为张伟先生本次发行前持股比例为百分之三十四"
)[:100]
_OCR_QUOTE = "发行人某要从事碳化硅衬底材料的研发某产和销售产品广泛应用于某能源汽车光伏储能轨道交通等领某报告期内公司营业收入持续增某客户集中度较高前五大客户销售某比分别为百分之三十一和百分之某十九公司控股股东及实际"

_PAGES: dict[int, str] = {
    3: "山东天岳先进科技股份有限公司（以下简称“天岳先进”）成立于2010年，主要从事碳化硅衬底材料的研发、生产和销售。",
    4: "公司控股股东为张伟先生，持股比例为35.00%。\n张伟先生同时担任公司董事长。",
    5: "截至本招股说明书签署日，公司不存在对生产经营",
    6: "产生重大不利影响的诉讼、仲裁事项。",
    7: "公司已就上述事项采取整改措施。",
    12: _OCR_PAGE,
}


def test_quote_with_newline_and_fullwidth_parens_is_verified() -> None:
    """AC1：引用含换行和全角括号差异 → verified。"""
    quote = (
        '山东天岳先进科技股份有限公司(以下简称"天岳先进")成立于2010年，\n'
        "主要从事碳化硅衬底材料的研发、生产和销售。"
    )
    assert verify_quote(quote, _PAGES, 3) == ("verified", None)


def test_quote_spanning_two_adjacent_pages_is_verified() -> None:
    """AC2：引用跨两页（page_start=n, page_end=n+1）→ verified。"""
    quote = "截至本招股说明书签署日，公司不存在对生产经营产生重大不利影响的诉讼、仲裁事项。"
    assert verify_quote(quote, _PAGES, 5, 6) == ("verified", None)


def test_rewritten_sentence_is_unverified_on_text_layer() -> None:
    """AC3：改写过的句子 → unverified（文本层不做 fuzzy，哪怕字面很接近）。"""
    quote = "张伟是公司的控股股东，持股35%。"
    assert verify_quote(quote, _PAGES, 4, ocr=False) == ("unverified", None)


def test_rewritten_sentence_stays_unverified_even_with_high_similarity() -> None:
    """AC3 的补充：文本层即使相似度高于阈值也不能 verified_fuzzy。"""
    quote = "公司控股股东为张伟先生，持股比例是35.00%。"
    assert verify_quote(quote, _PAGES, 4, ocr=False).status == "unverified"


def test_ocr_quote_with_similarity_093_is_verified_fuzzy() -> None:
    """AC4：OCR 页上相似度 0.93 的引用 → verified_fuzzy，similarity 0.93。"""
    result = verify_quote(_OCR_QUOTE, _PAGES, 12, ocr=True)

    assert result == ("verified_fuzzy", 0.93)
    assert result.similarity == pytest.approx(0.93)
    assert result.similarity is not None
    assert result.similarity >= FUZZY_THRESHOLD


def test_same_ocr_quote_is_unverified_when_page_is_not_ocr() -> None:
    """fuzzy 只在 OCR 页启用：同一对文本在文本层仍是 unverified。"""
    assert verify_quote(_OCR_QUOTE, _PAGES, 12, ocr=False) == ("unverified", None)


def test_exact_match_on_ocr_page_stays_verified() -> None:
    """OCR 页逐字通过时仍是 verified，不是 fuzzy。"""
    quote = "公司控股股东为张伟先生，持股比例为35.00%。"
    assert verify_quote(quote, _PAGES, 4, ocr=True) == ("verified", None)


def test_low_similarity_on_ocr_page_is_unverified() -> None:
    """OCR 页相似度低于阈值 → unverified，且不记录 similarity（data-model：仅 fuzzy 有值）。"""
    result = verify_quote("发行人主要生产锂离子电池正极材料", _PAGES, 12, ocr=True)
    assert result == ("unverified", None)


def test_quote_only_spans_at_most_two_pages() -> None:
    """引用最多跨相邻两页：page_end 超过 page_start+1 时不跨过中间页拼接。"""
    quote = "诉讼、仲裁事项。公司已就上述事项采取整改措施。"
    assert verify_quote(quote, _PAGES, 5, 7) == ("unverified", None)
    assert verify_quote(quote, _PAGES, 6, 7) == ("verified", None)


def test_missing_page_is_unverified() -> None:
    assert verify_quote("任何内容", _PAGES, 99) == ("unverified", None)


@pytest.mark.parametrize("quote", ["", "   \n\t "])
def test_empty_quote_is_unverified(quote: str) -> None:
    assert verify_quote(quote, _PAGES, 3) == ("unverified", None)


def test_reversed_page_range_is_normalized() -> None:
    assert verify_quote("公司控股股东为张伟先生", _PAGES, 4, 3) == ("verified", None)


def test_table_quote_verifies_against_table_text_on_its_page() -> None:
    """X17: page text excludes table regions, so table quotes are checked against the table cells."""
    from types import SimpleNamespace

    from nexus_extract_worker.service.quotes import pages_with_tables

    pages = {44: "一、发行人设立情况"}
    table = SimpleNamespace(page_start=44, page_end=44, cells=[["序号", "股东名称"], ["1", "宇阳实业"]])
    window = pages_with_tables(pages, [table])
    assert verify_quote("1 | 宇阳实业", window, 44).status == "verified"
    assert verify_quote("1 | 宇阳实业", pages, 44).status == "unverified"
    assert verify_quote("2 | 不存在", window, 44).status == "unverified"
