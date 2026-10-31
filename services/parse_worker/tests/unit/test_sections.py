"""Section tree from bookmarks and title scanning (T10 AC2, AC3 and heading edge cases)."""

from __future__ import annotations

import pymupdf
import pytest

from nexus_parse_worker.service.parsers import OutlineEntry, ParsedDoc, ParsedPage
from nexus_parse_worker.service.sections import SectionNode, build_sections, classify_section


def _pdf(page_texts: list[str], toc: list[list[object]] | None = None) -> bytes:
    doc = pymupdf.open()
    for text in page_texts:
        page = doc.new_page()
        for line_no, line in enumerate(text.splitlines()):
            page.insert_text((72, 72 + line_no * 18), line, fontsize=12, fontname="china-s")
    if toc:
        doc.set_toc(toc)
    return doc.tobytes()


def _parsed(data: bytes) -> ParsedDoc:
    doc = pymupdf.open(stream=data, filetype="pdf")
    pages = [
        ParsedPage(
            page_no=page_no,
            text=page.get_text("text"),
            parser="pymupdf",
            status="ok",
        )
        for page_no, page in enumerate(doc, start=1)
    ]
    outline = [
        OutlineEntry(level=level, title=title, page_no=page_no)
        for level, title, page_no in doc.get_toc(simple=True)
    ]
    return ParsedDoc(pages=pages, outline=outline)


def test_bookmarks_build_hierarchy_paths_and_kinds() -> None:
    toc = [
        [1, "第一节 释义", 1],
        [2, "一、一般释义", 1],
        [2, "二、专业术语", 2],
        [1, "第五节 发行人基本情况", 3],
        [2, "七、股本", 4],
        [2, "八、股东情况", 5],
        [1, "第十节 董事、监事、高级管理人员", 7],
    ]
    parsed = _parsed(_pdf([f"正文 {number}" for number in range(1, 9)], toc))

    sections = build_sections(parsed)

    assert [section.level for section in sections] == [1, 2, 2, 1, 2, 2, 1]
    assert [section.path for section in sections] == [
        "第一节 释义",
        "第一节 释义/一、一般释义",
        "第一节 释义/二、专业术语",
        "第五节 发行人基本情况",
        "第五节 发行人基本情况/七、股本",
        "第五节 发行人基本情况/八、股东情况",
        "第十节 董事、监事、高级管理人员",
    ]
    assert [section.parent_ordinal for section in sections] == [None, 0, 0, None, 3, 3, None]
    assert [section.kind for section in sections] == [
        "definitions",
        "definitions",
        "other",
        "other",
        "shareholders",
        "shareholders",
        "officers",
    ]
    assert [(section.start_page, section.end_page) for section in sections] == [
        (1, 2),
        (1, 1),
        (2, 2),
        (3, 6),
        (4, 4),
        (5, 6),
        (7, 8),
    ]


def test_without_bookmarks_detects_chapter_heading() -> None:
    parsed = _parsed(_pdf(["封面", "第五节 发行人基本情况", "正文内容"]))

    sections = build_sections(parsed)

    assert len(sections) == 1
    assert sections[0].title == "第五节 发行人基本情况"
    assert sections[0].start_page == 2
    assert sections[0].end_page == 3
    assert sections[0].kind == "other"


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("第十二节 释义", "definitions"),
        ("第１２节 释义", "definitions"),
        ("第十二章 关联交易", "related_transactions"),
        ("第十二节", "other"),
    ],
)
def test_heading_with_chinese_and_fullwidth_numbers(title: str, kind: str) -> None:
    parsed = _parsed(_pdf([title]))

    sections = build_sections(parsed)

    assert len(sections) == 1
    assert sections[0].title == title
    assert sections[0].kind == kind


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("第四节 释义", "definitions"),
        ("第六节 股本及股东情况", "shareholders"),
        ("第十节 董事、监事、高级管理人员", "officers"),
        ("第七节 关联方", "related_parties"),
        ("第八节 关联交易", "related_transactions"),
        ("第九节 主要客户及供应商", "customers_suppliers"),
        ("问题 3 关于关联方", "inquiry_question"),
        ("问题三 关于关联方", "inquiry_question"),
        ("第二节 子公司情况", "subsidiaries"),
        ("第三节 基石投资者", "cornerstone"),
        ("第一节 历史沿革及重组", "history_restructuring"),
        ("第五节 发行人基本情况", "other"),
    ],
)
def test_section_kind_keyword_table(title: str, kind: str) -> None:
    assert classify_section(title) == kind


def test_empty_document_has_no_sections() -> None:
    assert build_sections(ParsedDoc()) == []


def test_section_node_defaults() -> None:
    node = SectionNode(
        ordinal=0,
        level=1,
        title="第一节 释义",
        path="第一节 释义",
        kind="definitions",
        start_page=1,
        end_page=1,
    )

    assert node.parent_ordinal is None


def test_sub_headings_without_bookmarks_follow_their_numbering() -> None:
    """颖泰生物公开发行说明书（审议稿）无书签：只认第X节时股东/董监高/客户全被归为 other。"""
    page = lambda no, *lines: ParsedPage(page_no=no, text="\n".join(lines))  # noqa: E731
    parsed = ParsedDoc(
        pages=[
            page(34, "第四节 发行人基本情况", "一、 发行人基本信息"),
            page(36, "二、 发行人挂牌期间的基本情况", "三、 发行人的股权结构"),
            page(37, "四、 发行人股东及实际控制人情况", "（一）控股股东"),
            page(39, "（二）其他主要股东"),
            page(56, "五、 发行人股本情况", "六、 影响发行人股权结构的事项", "七、 发行人子公司情况 "),
            page(79, "八、 董事、监事、高级管理人员"),
            page(90, "九、 重要承诺"),
            # 承诺函正文里的编号段落：打破顺序，不是标题
            page(
                93,
                "四、自本承诺函出具日起，本公司承诺赔偿发行人因本公司违反本承诺函所作任何承诺",
                "二、本人将尽量避免关联交易",
            ),
            page(106, "十、 其他事项 "),
            page(115, "第五节 业务和技术", "一、 发行人主营业务、主要产品或服务情况 "),
            page(140, "六六六、滴滴涕、毒杀芬"),
            page(143, "二、 行业基本情况"),
            page(171, "三、 发行人业务情况", "（一）发行人销售情况和主要客户"),
            page(175, "（二）发行人的采购情况和主要供应商"),
            page(186, "四、 关键资源要素"),
        ]
    )
    nodes = build_sections(parsed)
    by_title = {node.title.strip(): node for node in nodes}

    assert by_title["四、 发行人股东及实际控制人情况"].kind == "shareholders"
    assert by_title["四、 发行人股东及实际控制人情况"].level == 2
    assert by_title["（一）控股股东"].kind == "shareholders"
    assert by_title["（一）控股股东"].level == 3
    assert by_title["八、 董事、监事、高级管理人员"].kind == "officers"
    assert by_title["七、 发行人子公司情况"].kind == "subsidiaries"
    assert by_title["（一）发行人销售情况和主要客户"].kind == "customers_suppliers"
    assert by_title["（二）发行人的采购情况和主要供应商"].kind == "customers_suppliers"
    assert (
        by_title["（二）发行人的采购情况和主要供应商"].start_page,
        by_title["（二）发行人的采购情况和主要供应商"].end_page,
    ) == (175, 185)
    assert by_title["八、 董事、监事、高级管理人员"].end_page == 89
    assert not any(node.title.startswith(("四、自本承诺函", "二、本人", "六六六")) for node in nodes)
    assert [node.title for node in nodes if node.level == 1] == ["第四节 发行人基本情况", "第五节 业务和技术"]
