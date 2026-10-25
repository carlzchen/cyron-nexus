"""抽取切片规划（spec 11.3）：按 kind 路由、超预算切分、表格不截断。"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise

import pytest

from nexus_extract_worker.service.planning import ExtractChunk, plan_extraction_chunks


@dataclass(frozen=True)
class _Section:
    ordinal: int
    kind: str
    start_page: int
    end_page: int
    path: str = ""


@dataclass(frozen=True)
class _Table:
    page_start: int
    cells: list[list[str]]
    header_rows: int = 1
    ordinal: int = 0
    page_end: int | None = None


def _paragraph(index: int, length: int = 20) -> str:
    return f"第{index}段" + "碳化硅衬底材料研发生产销售" * 2


def _pages(*page_numbers: int) -> dict[int, str]:
    return {
        page_no: "\n\n".join(_paragraph(page_no * 100 + offset) for offset in range(3))
        for page_no in page_numbers
    }


def test_only_requested_section_kind_is_planned() -> None:
    sections = [
        _Section(ordinal=1, kind="definitions", start_page=1, end_page=1),
        _Section(ordinal=2, kind="shareholders", start_page=10, end_page=11, path="第五节/七、股本"),
        _Section(ordinal=3, kind="officers", start_page=20, end_page=20),
    ]

    chunks = plan_extraction_chunks(sections, _pages(1, 10, 11, 20), [], "shareholders", budget=400)

    assert chunks
    assert {chunk.section_kind for chunk in chunks} == {"shareholders"}
    assert {chunk.section_ordinal for chunk in chunks} == {2}
    assert {chunk.section_path for chunk in chunks} == {"第五节/七、股本"}
    assert [chunk.ordinal for chunk in chunks] == list(range(len(chunks)))


def test_oversized_section_is_split_and_tables_are_never_truncated() -> None:
    """edge case：超预算章节被切分，表格不截断（表格按行切并重复表头）。"""
    rows = [[f"股东{i:02d}", f"{i}.00%"] for i in range(1, 26)]
    table = _Table(page_start=11, cells=[["股东名称", "持股比例"], *rows], header_rows=1, ordinal=0)
    sections = [_Section(ordinal=1, kind="shareholders", start_page=10, end_page=11)]
    pages = {
        10: "\n\n".join(_paragraph(index) for index in range(12)),
        11: "\n\n".join(_paragraph(index) for index in range(12, 18)),
    }

    chunks = plan_extraction_chunks(sections, pages, [table], "shareholders", budget=80)

    text_chunks = [chunk for chunk in chunks if not chunk.is_table]
    table_chunks = [chunk for chunk in chunks if chunk.is_table]

    assert len(text_chunks) > 1, "超预算的章节必须被切成多个切片"
    assert all(chunk.token_count <= 80 for chunk in text_chunks)
    assert len(table_chunks) > 1, "超预算的长表必须按行切"

    header = "股东名称 | 持股比例"
    for chunk in table_chunks:
        lines = chunk.text.splitlines()
        assert lines[0] == header, "每个表格切片都要重复表头"
        assert set(lines[1:]).issubset({f"{row[0]} | {row[1]}" for row in rows})

    rendered_rows = [line for chunk in table_chunks for line in chunk.text.splitlines()[1:]]
    assert rendered_rows == [f"{row[0]} | {row[1]}" for row in rows], "所有行都必须完整出现且顺序不变"

    covered = sorted(
        (chunk.row_start, chunk.row_end) for chunk in table_chunks if chunk.row_start is not None
    )
    assert covered[0][0] == 0
    assert covered[-1][1] == len(rows)
    assert all(left[1] == right[0] for left, right in pairwise(covered))


def test_single_row_larger_than_budget_is_not_cut() -> None:
    """一行本身就超过预算时仍然整行保留（表格永远不从中间截断）。"""
    long_cell = "碳化硅衬底材料研发生产销售" * 20
    table = _Table(
        page_start=5,
        cells=[["交易对手", "金额"], ["某某有限公司", long_cell]],
        header_rows=1,
        ordinal=3,
    )
    sections = [_Section(ordinal=1, kind="customers_suppliers", start_page=5, end_page=5)]

    chunks = plan_extraction_chunks(
        sections, {5: "前五大客户情况如下："}, [table], "customers_suppliers", budget=20
    )

    table_chunks = [chunk for chunk in chunks if chunk.is_table]
    assert len(table_chunks) == 1
    assert long_cell in table_chunks[0].text
    assert table_chunks[0].token_count > 20
    assert table_chunks[0].table_ordinal == 3


def test_table_chunks_are_isolated_from_text() -> None:
    table = _Table(page_start=6, cells=[["客户", "占比"], ["甲公司", "10%"]], header_rows=1)
    sections = [_Section(ordinal=1, kind="customers_suppliers", start_page=6, end_page=6)]

    chunks = plan_extraction_chunks(
        sections,
        {6: "\n\n".join(_paragraph(index) for index in range(6))},
        [table],
        "customers_suppliers",
        budget=60,
    )

    assert any(chunk.is_table for chunk in chunks)
    for chunk in chunks:
        if chunk.is_table:
            assert chunk.text.startswith("客户 | 占比")
        else:
            assert "客户 | 占比" not in chunk.text


def test_adjacent_text_chunks_overlap_by_about_ten_percent() -> None:
    """相邻切片重叠约 10%：上一片最后一段出现在下一片开头。"""
    paragraphs = [f"第{index}段" + "碳化硅衬底材料研发生产" for index in range(12)]
    sections = [_Section(ordinal=1, kind="shareholders", start_page=7, end_page=7)]

    chunks = plan_extraction_chunks(sections, {7: "\n\n".join(paragraphs)}, [], "shareholders", budget=60)

    assert len(chunks) > 1
    shared = [
        (left, right)
        for left, right in pairwise(chunks)
        if left.text.split("\n")[-1] and left.text.split("\n")[-1] in right.text
    ]
    assert shared, "切片之间应有上下文重叠"


def test_child_section_with_covered_pages_is_not_duplicated() -> None:
    sections = [
        _Section(ordinal=1, kind="shareholders", start_page=10, end_page=10),
        _Section(ordinal=2, kind="shareholders", start_page=10, end_page=10),
    ]

    chunks = plan_extraction_chunks(sections, {10: "股本结构如下。"}, [], "shareholders", budget=100)

    assert len(chunks) == 1
    assert chunks[0].section_ordinal == 1


def test_section_without_text_pages_is_skipped() -> None:
    sections = [_Section(ordinal=1, kind="shareholders", start_page=30, end_page=30)]

    assert plan_extraction_chunks(sections, {1: "封面"}, [], "shareholders", budget=100) == []


def test_pages_can_be_given_as_page_objects() -> None:
    class _Page:
        def __init__(self, page_no: int, text: str) -> None:
            self.page_no = page_no
            self.text = text

    sections = [_Section(ordinal=1, kind="officers", start_page=2, end_page=2)]

    chunks = plan_extraction_chunks(
        sections, [_Page(2, "董事、监事、高级管理人员情况。")], [], "officers", 100
    )

    assert [chunk.text for chunk in chunks] == ["董事、监事、高级管理人员情况。"]


def test_token_count_uses_cjk_per_char_and_other_chars_per_four() -> None:
    """与 nexus_common.llm.count_tokens 的 M1 口径一致：CJK 1 token/字，其余 4 字符 1 token。"""
    sections = [_Section(ordinal=1, kind="officers", start_page=1, end_page=1)]

    chinese = plan_extraction_chunks(sections, {1: "董事任期"}, [], "officers", budget=100)
    ascii_text = plan_extraction_chunks(sections, {1: "abcd"}, [], "officers", budget=100)
    ascii_over = plan_extraction_chunks(sections, {1: "abcde"}, [], "officers", budget=100)

    assert chinese[0].token_count == 4
    assert ascii_text[0].token_count == 1
    assert ascii_over[0].token_count == 2


@pytest.mark.parametrize("budget", [0, -1])
def test_budget_must_be_positive(budget: int) -> None:
    with pytest.raises(ValueError, match="budget"):
        plan_extraction_chunks([], {}, [], "shareholders", budget)


def test_multiple_section_kinds_can_be_routed_together() -> None:
    sections = [
        _Section(ordinal=1, kind="customers_suppliers", start_page=1, end_page=1),
        _Section(ordinal=2, kind="related_transactions", start_page=2, end_page=2),
        _Section(ordinal=3, kind="definitions", start_page=3, end_page=3),
    ]

    chunks = plan_extraction_chunks(
        sections,
        {1: "客户甲。", 2: "关联交易。", 3: "释义。"},
        [],
        "customers_suppliers,related_transactions",
        budget=50,
    )

    assert [chunk.section_kind for chunk in chunks] == ["customers_suppliers", "related_transactions"]
    assert all(isinstance(chunk, ExtractChunk) for chunk in chunks)
