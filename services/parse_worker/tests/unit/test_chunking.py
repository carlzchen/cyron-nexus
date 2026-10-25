"""Retrieval chunks: 500-token packing and table splitting with repeated headers (T10 AC5)."""

from __future__ import annotations

import pymupdf

from nexus_parse_worker.service import parsers
from nexus_parse_worker.service.chunking import RETRIEVAL_TOKEN_BUDGET, make_retrieval_chunks
from nexus_parse_worker.service.parsers import ParsedDoc, ParsedPage, ParsedTable
from nexus_parse_worker.service.sections import SectionNode, build_sections


def _table_pdf(rows: list[list[str]]) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    x0, y0 = 40.0, 40.0
    column_width = 250.0
    row_height = 18.0
    width = column_width * len(rows[0])
    height = row_height * len(rows)
    for row_no in range(len(rows) + 1):
        page.draw_line((x0, y0 + row_no * row_height), (x0 + width, y0 + row_no * row_height))
    for column_no in range(len(rows[0]) + 1):
        page.draw_line(
            (x0 + column_no * column_width, y0),
            (x0 + column_no * column_width, y0 + height),
        )
    for row_no, row in enumerate(rows):
        for column_no, value in enumerate(row):
            page.insert_text(
                (x0 + column_no * column_width + 3, y0 + row_no * row_height + 13),
                value,
                fontsize=7,
            )
    return doc.tobytes()


def _raise(_data: bytes) -> list[parsers.ParsedPage]:
    raise RuntimeError("mineru unavailable in this test")


def _raise_docling(_data: bytes, _page_count: int) -> list[parsers.ParsedPage]:
    raise RuntimeError("docling unavailable in this test")


def _section(start_page: int = 1, end_page: int = 1) -> SectionNode:
    return SectionNode(
        ordinal=0,
        level=1,
        title="第一节 释义",
        path="第一节 释义",
        kind="definitions",
        start_page=start_page,
        end_page=end_page,
    )


def test_parsed_table_of_40_rows_is_not_truncated(monkeypatch) -> None:
    rows = [["H1", "H2"]] + [[f"row-{number}", f"value-{number}"] for number in range(40)]
    monkeypatch.setattr(parsers, "_parse_with_mineru", _raise)
    monkeypatch.setattr(parsers, "_parse_with_docling", _raise_docling)

    parsed = parsers.parse_pdf(_table_pdf(rows))
    sections = build_sections(parsed)
    chunks = make_retrieval_chunks(parsed, sections)

    table_chunks = [chunk for chunk in chunks if chunk.is_table]
    assert len(table_chunks) == 1
    assert len(parsed.pages[0].tables) == 1
    assert len(parsed.pages[0].tables[0].cells) == 41
    table_text = table_chunks[0].text
    assert "H1" in table_text
    assert "H2" in table_text
    for number in range(40):
        assert f"row-{number}" in table_text
        assert f"value-{number}" in table_text
    assert table_chunks[0].token_count <= RETRIEVAL_TOKEN_BUDGET


def test_over_budget_table_splits_by_row_and_repeats_header() -> None:
    header = ["名称", "金额"]
    body = [[f"第{number}行" + "公司" * 40, "1000"] for number in range(40)]
    table = ParsedTable(page_no=1, cells=[header, *body], header_rows=1)
    parsed = ParsedDoc(
        pages=[ParsedPage(page_no=1, text="", tables=[table], parser="pymupdf", status="ok")],
        outline=[],
    )

    chunks = make_retrieval_chunks(parsed, [])

    assert len(chunks) > 1
    seen_rows: list[str] = []
    for chunk in chunks:
        assert chunk.is_table
        lines = chunk.text.splitlines()
        assert lines[0] == "| 名称 | 金额 |"
        assert lines[1] == "| --- | --- |"
        for line in lines[2:]:
            seen_rows.append(line)
    assert len(seen_rows) == 40
    assert len(set(seen_rows)) == 40
    for number in range(40):
        assert sum(f"第{number}行" in row for row in seen_rows) == 1


def test_table_header_row_is_repeated_in_every_piece() -> None:
    header = [["字段", "说明"], ["编号", "备注"]]
    body = [[f"r{number}", "很长的说明文字" * 30] for number in range(30)]
    table = ParsedTable(page_no=3, cells=[*header, *body], header_rows=2, page_end=4)
    parsed = ParsedDoc(
        pages=[ParsedPage(page_no=3, text="", tables=[table], parser="pymupdf", status="ok")],
        outline=[],
    )

    chunks = make_retrieval_chunks(parsed, [])

    assert len(chunks) > 1
    for chunk in chunks:
        lines = chunk.text.splitlines()
        assert lines[0] == "| 字段 | 说明 |"
        assert lines[1] == "| 编号 | 备注 |"
        assert lines[2] == "| --- | --- |"
        assert chunk.page_start == 3
        assert chunk.page_end == 4


def test_text_chunks_stay_within_budget_and_cover_paragraphs() -> None:
    paragraphs = [f"第{number}段" + "这是发行人基本情况的说明。" * 20 for number in range(30)]
    page = ParsedPage(
        page_no=1,
        text="\n\n".join(paragraphs),
        parser="pymupdf",
        status="ok",
    )
    parsed = ParsedDoc(pages=[page], outline=[])
    sections = [_section(1, 1)]

    chunks = make_retrieval_chunks(parsed, sections)

    assert len(chunks) > 1
    combined = "".join(chunk.text for chunk in chunks).replace("\n", "").replace(" ", "")
    for paragraph in paragraphs:
        assert paragraph in combined
    for chunk in chunks:
        assert chunk.token_count <= RETRIEVAL_TOKEN_BUDGET
        assert chunk.section_ordinal == 0
        assert chunk.page_start == 1
        assert chunk.page_end == 1
        assert not chunk.is_table
        assert chunk.bm25_tokens


def test_needs_manual_page_produces_no_chunks() -> None:
    parsed = ParsedDoc(
        pages=[
            ParsedPage(page_no=1, text="", parser="pymupdf", status="needs_manual"),
            ParsedPage(page_no=2, text="第二页有正文。", parser="pymupdf", status="ok"),
        ],
        outline=[],
    )

    chunks = make_retrieval_chunks(parsed, [])

    assert chunks
    assert all(chunk.page_start != 1 and chunk.page_end != 1 for chunk in chunks)


def test_empty_document_produces_no_chunks() -> None:
    assert make_retrieval_chunks(ParsedDoc(), []) == []


def test_chunks_use_section_ordinal_from_page_range() -> None:
    sections = [
        SectionNode(
            ordinal=0,
            level=1,
            title="第一节 释义",
            path="第一节 释义",
            kind="definitions",
            start_page=1,
            end_page=1,
        ),
        SectionNode(
            ordinal=1,
            level=1,
            title="第二节 股本",
            path="第二节 股本",
            kind="shareholders",
            start_page=2,
            end_page=2,
        ),
    ]
    parsed = ParsedDoc(
        pages=[
            ParsedPage(page_no=1, text="第一页正文。", parser="pymupdf", status="ok"),
            ParsedPage(page_no=2, text="第二页正文。", parser="pymupdf", status="ok"),
        ],
        outline=[],
    )

    chunks = make_retrieval_chunks(parsed, sections)

    assert [chunk.section_ordinal for chunk in chunks] == [0, 1]
