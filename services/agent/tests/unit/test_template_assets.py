"""Unit tests for the four built-in docx template assets (T39).

Covers AC1–AC4 plus the three edge cases from the task entry:

* 目录项“不适用”必须能带原因（每个目录项都有 status/reason 占位）；
* 表格跨页时表头重复（``w:tblHeader``）；
* 模板里不能出现“未发现”字样的默认值。
"""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import yaml
from docx import Document
from docx.oxml.ns import qn
from jsonschema import Draft202012Validator, ValidationError

from nexus_agent.templates import TEMPLATES, TemplateAsset
from nexus_agent.templates import build as template_build
from nexus_agent.templates.docx_utils import (
    document_text,
    extract_placeholders,
    find_table_by_header,
    iter_paragraphs,
    table_header_labels,
)
from nexus_agent.templates.mapping import (
    WHEN_MISSING_VALUES,
    TemplateMappingError,
    load_mapping,
    mapping_schema,
)
from nexus_agent.templates.render import render_docx

BUILTIN_CODES = {"sac_ipo", "cicpa_1323", "kyb_ubo", "generic_dd", "wolfsberg_kyc", "big4_kyc"}

#: AC2: every number named by spec §1.2 and by the T39 description.
REQUIRED_SAC_CODES = {
    "5-12-1-1",
    "5-12-1-2",
    "5-12-13",
    "5-12-14",
    "5-12-14-1",
    "5-12-14-2",
    "5-12-14-3",
    "5-12-14-4",
    "5-12-14-5",
    "5-12-14-6",
    "3-8-2",
    "3-8-3",
    "3-8-4",
    "3-8-8",
    "1-1-4",
    "1-6-1",
    "1-6-2",
    "1-6-5",
    "1-6-8",
    "1-6-9",
    "2-2-6-5",
    "2-2-11-3",
    "2-3-4-5",
    "2-3-7-3",
}


def _raw_mapping(asset: TemplateAsset) -> dict[str, Any]:
    return yaml.safe_load(asset.mapping_path.read_text(encoding="utf-8"))


def _context(asset: TemplateAsset) -> dict[str, Any]:
    items: dict[str, dict[str, Any]] = {}
    for item in asset.items:
        items[item.code] = {"body": f"{item.code} 正文", "status": "已生成", "reason": ""}
        if item.table is not None:
            items[item.code]["rows"] = []
    return {
        "project": {"title": "样本项目"},
        "manifest": {"template_version": "1.0.0"},
        "item": items,
    }


def _rendered_text(data: bytes) -> str:
    return "\n".join(paragraph.text for paragraph in iter_paragraphs(Document(BytesIO(data))))


# --------------------------------------------------------------------------- AC1


def test_registry_contains_the_builtin_templates() -> None:
    assert set(TEMPLATES) == BUILTIN_CODES
    for asset in TEMPLATES.values():
        assert asset.docx_path.is_file()
        assert asset.mapping_path.is_file()
        assert asset.items


def test_placeholders_match_mapping() -> None:
    """AC1: body placeholders ↔ items[].body, and no placeholder is left unmapped."""
    for asset in TEMPLATES.values():
        body_placeholders = {name for name in asset.placeholders if name.endswith(".body")}
        assert body_placeholders == {item.body for item in asset.items}

        expected = {"project.title", "manifest.template_version"}
        for item in asset.items:
            assert item.body == f'item["{item.code}"].body'
            expected.update({item.body, item.status_placeholder, item.reason_placeholder})
        # Exact equality: any extra placeholder would be an unmapped one.
        assert asset.placeholders == expected


def test_placeholders_are_jinja_renderable() -> None:
    """The bracket notation must be legal Jinja (dot notation is not, for SAC codes)."""
    jinja2 = pytest.importorskip("jinja2")
    environment = jinja2.Environment()
    context = {
        "project": {"title": "项目 A"},
        "manifest": {"template_version": "1.0.0"},
        "item": {"5-12-14-1": {"body": "正文", "status": "已生成", "reason": ""}},
    }
    template = environment.from_string(
        '{{ project.title }} {{ item["5-12-14-1"].body }} {{ item["5-12-14-1"].status }}'
    )
    assert template.render(**context) == "项目 A 正文 已生成"


# --------------------------------------------------------------------------- AC2


def test_sac_ipo_covers_required_codes() -> None:
    codes = {item.code for item in TEMPLATES["sac_ipo"].items}
    assert REQUIRED_SAC_CODES <= codes

    # The six 5-12-14 sub-items are not just a count: each one is a separate catalogue item.
    subitems = {code for code in codes if re.fullmatch(r"5-12-14-[0-9]+", code)}
    assert subitems == {f"5-12-14-{index}" for index in range(1, 7)}


def test_sac_ipo_items_declare_source_and_when_missing() -> None:
    for item in TEMPLATES["sac_ipo"].items:
        assert item.source in {"rule", "fact_query", "graph", "manual", "screening"}
        assert item.when_missing in WHEN_MISSING_VALUES


# --------------------------------------------------------------------------- AC3


def _kyb_context() -> dict[str, Any]:
    asset = TEMPLATES["kyb_ubo"]
    context = _context(asset)
    context["item"]["ubo-owners"]["rows"] = [
        {
            "name": "张三",
            "ratio": "40%",
            "control_type": "直接持股",
            "path": "张三→甲公司",
            "completeness": "完整",
        },
        {
            "name": "李四",
            "ratio": "30%",
            "control_type": "间接持股",
            "path": "李四→乙公司→甲公司",
            "id_number": None,
            "completeness": "完整",
        },
        {
            "name": "王五",
            "ratio": "25%",
            "control_type": "表决权委托",
            "path": "王五→丙公司→甲公司",
            "id_number": "",
            "completeness": "完整",
        },
    ]
    return context


def test_kyb_template_marks_missing_id() -> None:
    asset = TEMPLATES["kyb_ubo"]
    data = render_docx(asset, _kyb_context())
    document = Document(BytesIO(data))
    labels = [column.label for column in next(i for i in asset.items if i.code == "ubo-owners").table.columns]
    table = find_table_by_header(document, labels)
    assert table is not None
    assert len(table.rows) == 1 + 3  # header + the three owners

    header = [cell.text for cell in table.rows[0].cells]
    id_index = header.index("证件号码")
    assert [row.cells[id_index].text for row in table.rows[1:]] == ["待客户提供"] * 3


def test_kyb_render_has_no_empty_cells() -> None:
    asset = TEMPLATES["kyb_ubo"]
    data = render_docx(asset, _kyb_context())
    document = Document(BytesIO(data))
    labels = [column.label for column in next(i for i in asset.items if i.code == "ubo-owners").table.columns]
    table = find_table_by_header(document, labels)
    assert table is not None
    for row in table.rows:
        assert all(cell.text.strip() for cell in row.cells), [cell.text for cell in row.cells]
    names = [row.cells[0].text for row in table.rows[1:]]
    assert names == ["张三", "李四", "王五"]


# --------------------------------------------------------------------------- AC4


def test_every_mapping_passes_schema() -> None:
    validator = Draft202012Validator(mapping_schema())
    for asset in TEMPLATES.values():
        validator.validate(_raw_mapping(asset))


def test_every_item_declares_when_missing() -> None:
    assert "when_missing" in mapping_schema()["$defs"]["item"]["required"]
    validator = Draft202012Validator(mapping_schema())
    for asset in TEMPLATES.values():
        raw = _raw_mapping(asset)
        for item in raw["items"]:
            assert item["when_missing"] in WHEN_MISSING_VALUES
            assert item["source"] in {"rule", "fact_query", "graph", "manual", "screening"}
        validator.validate(raw)


def test_item_missing_when_missing_is_rejected(tmp_path: Path) -> None:
    raw = _raw_mapping(TEMPLATES["sac_ipo"])
    del raw["items"][0]["when_missing"]

    with pytest.raises(ValidationError):
        Draft202012Validator(mapping_schema()).validate(raw)

    broken = tmp_path / "mapping.yaml"
    broken.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    with pytest.raises(TemplateMappingError, match="when_missing"):
        load_mapping(broken)


# --------------------------------------------------------------------------- edge cases


def test_every_item_has_a_reason_placeholder() -> None:
    """“不适用”必须能带原因：每个目录项都有 status 与 reason 占位。"""
    for asset in TEMPLATES.values():
        for item in asset.items:
            assert item.reason_placeholder in asset.placeholders
            assert item.status_placeholder in asset.placeholders


def test_not_applicable_item_renders_reason() -> None:
    asset = TEMPLATES["sac_ipo"]
    context = _context(asset)
    context["item"]["5-12-14-6"] = {
        "body": "本目录项不适用。",
        "status": "不适用",
        "reason": "报告期内无关联方注销或转让",
    }
    text = _rendered_text(render_docx(asset, context))
    assert "不适用" in text
    assert "报告期内无关联方注销或转让" in text


def test_table_headers_repeat_on_page_break() -> None:
    """Every table's first row carries w:tblHeader, and headers match the mapping columns."""
    for asset in TEMPLATES.values():
        document = Document(str(asset.docx_path))
        table_items = [item for item in asset.items if item.table is not None]
        assert table_items, f"{asset.code} has no table to check"
        assert len(document.tables) == len(table_items)
        for item, table in zip(table_items, document.tables, strict=True):
            assert table_header_labels(table) == item.table.labels
            header_row = table.rows[0]
            tr_pr = header_row._tr.find(qn("w:trPr"))
            assert tr_pr is not None
            assert tr_pr.find(qn("w:tblHeader")) is not None


def test_templates_do_not_bake_in_not_found_text() -> None:
    """Empty results are filled by the render layer as 经核查未发现; templates stay neutral."""
    for asset in TEMPLATES.values():
        assert "未发现" not in document_text(asset.docx_path)
        assert "未发现" not in asset.mapping_path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- build reproducibility


def test_build_script_reproduces_assets(tmp_path: Path) -> None:
    written = template_build.build_all(tmp_path)
    assert len(written) == len(TEMPLATES)
    for asset in TEMPLATES.values():
        rebuilt = tmp_path / asset.code / "template.docx"
        assert rebuilt in written
        assert extract_placeholders(rebuilt) == asset.placeholders


def test_render_replaces_globals_and_item_body() -> None:
    asset = TEMPLATES["generic_dd"]
    context = _context(asset)
    context["item"]["conclusion"]["body"] = "总体结论正文"
    text = _rendered_text(render_docx(asset, context))
    assert "样本项目" in text
    assert "1.0.0" in text
    assert "总体结论正文" in text
    assert "{{" not in text
