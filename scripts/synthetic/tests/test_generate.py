"""T35 unit tests: deterministic synthetic corpus with planted private-data patterns."""

from __future__ import annotations

import csv
import hashlib
import inspect
import io
import json
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402
from docx import Document  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

from scripts.synthetic.generate import (  # noqa: E402
    BANK_FORMATS,
    FULL_WIDTH_RE,
    MANIFEST_FILENAME,
    RELATED_ADDRESS,
    SYNTHETIC_MARKER,
    THOUSANDS_RE,
    generate,
    main,
    pv01_matches,
    pv02_matches,
    pv03_matches,
    pv04_matches,
    pv05_matches,
    pv06_matches,
    pv07_matches,
)

BANK_PATTERNS = ("PV-01", "PV-02", "PV-03", "PV-04", "PV-05")
ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


@dataclass(frozen=True)
class ParsedRow:
    source_row: int
    date_text: str
    txn_date: date
    direction: str
    amount: Decimal
    balance: Decimal
    counterparty: str
    summary: str


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory):
    out_dir = tmp_path_factory.mktemp("synthetic-corpus")
    manifest = generate(out_dir, seed=42, patterns_per_type=2)
    return manifest


def _manifest_dict(manifest) -> dict:
    return json.loads((manifest.out_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _parse_decimal(value: str) -> Decimal:
    cleaned = unicodedata.normalize("NFKC", value).replace(",", "").replace(" ", "")
    return Decimal(cleaned)


def _parse_date(value: str) -> date:
    text = unicodedata.normalize("NFKC", value)
    if "年" in text:
        match = re.fullmatch(r"(\d{4})年(\d{1,2})月(\d{1,2})日", text)
        assert match is not None, text
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    if "/" in text:
        year, month, day = text.split("/")
        return date(int(year), int(month), int(day))
    assert len(text) == 8, text
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


def _read_bank(path: Path) -> list[ParsedRow]:
    if path.suffix == ".csv":
        return _read_bank_csv(path)
    return _read_bank_xlsx(path)


def _read_bank_csv(path: Path) -> list[ParsedRow]:
    rows: list[ParsedRow] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    header_seen = False
    for line_number, line in enumerate(lines, start=1):
        if line.startswith("#"):
            continue
        if not header_seen:
            header_seen = True
            continue
        cells = next(csv.reader([line]))
        signed = _parse_decimal(cells[1])
        rows.append(
            ParsedRow(
                source_row=line_number,
                date_text=cells[0],
                txn_date=_parse_date(cells[0]),
                direction="in" if signed >= 0 else "out",
                amount=abs(signed),
                balance=_parse_decimal(cells[2]),
                counterparty=cells[3],
                summary=cells[5],
            )
        )
    return rows


def _read_bank_xlsx(path: Path) -> list[ParsedRow]:
    fmt = next(item for item in BANK_FORMATS if item.filename == path.name)
    workbook = load_workbook(io.BytesIO(path.read_bytes()), data_only=True)
    worksheet = workbook.worksheets[0]
    rows: list[ParsedRow] = []
    for offset, values in enumerate(worksheet.iter_rows(min_row=fmt.header_rows + 1, values_only=True)):
        if values[0] is None:
            continue
        source_row = fmt.header_rows + 1 + offset
        cells = ["" if value is None else str(value) for value in values]
        if fmt.amount_style == "debit_credit":
            debit, credit = cells[2], cells[3]
            direction = "out" if debit else "in"
            amount_text = debit or credit
            balance_text, counterparty, summary = cells[4], cells[5], cells[7]
        else:
            amount_text = cells[1]
            direction = "in" if cells[2] == "收入" else "out"
            balance_text, counterparty, summary = cells[3], cells[4], cells[6]
        rows.append(
            ParsedRow(
                source_row=source_row,
                date_text=cells[0],
                txn_date=_parse_date(cells[0]),
                direction=direction,
                amount=_parse_decimal(amount_text),
                balance=_parse_decimal(balance_text),
                counterparty=counterparty,
                summary=summary,
            )
        )
    return rows


def _signed(row: ParsedRow) -> Decimal:
    return row.amount if row.direction == "in" else -row.amount


def _all_text(path: Path) -> tuple[str, str]:
    """Return (visible text, metadata text) for a generated file."""
    if path.suffix == ".xlsx":
        workbook = load_workbook(io.BytesIO(path.read_bytes()), data_only=True)
        cells: list[str] = []
        for worksheet in workbook.worksheets:
            for row in worksheet.iter_rows(values_only=True):
                cells.extend("" if value is None else str(value) for value in row)
        properties = workbook.properties
        metadata = " ".join(
            str(value)
            for value in (
                properties.title,
                properties.subject,
                properties.description,
                properties.keywords,
                properties.category,
            )
            if value
        )
        return "\n".join(cells), metadata
    if path.suffix == ".csv":
        return path.read_text(encoding="utf-8"), ""
    if path.suffix == ".docx":
        document = Document(io.BytesIO(path.read_bytes()))
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        core = document.core_properties
        metadata = " ".join(
            str(value)
            for value in (core.title, core.subject, core.comments, core.keywords, core.category)
            if value
        )
        return text, metadata
    assert path.suffix == ".pdf"
    document = pymupdf.open(stream=path.read_bytes(), filetype="pdf")
    try:
        text = "\n".join(page.get_text() for page in document)
        metadata = " ".join(str(value) for value in document.metadata.values() if value)
    finally:
        document.close()
    return text, metadata


def _contract_price(path: Path) -> Decimal:
    text, _ = _all_text(path)
    match = re.search(r"单价：([0-9,.]+) 元/件", text)
    assert match is not None, text
    return _parse_decimal(match.group(1))


def _visit_address(path: Path) -> str:
    text, _ = _all_text(path)
    match = re.search(r"走访地点：(.+)", text)
    assert match is not None, text
    return match.group(1).strip()


# --------------------------------------------------------------------------- AC1


def test_reproducible(generated, tmp_path: Path) -> None:
    assert inspect.signature(generate).parameters["patterns_per_type"].default == 2
    assert generated.seed == 42

    first = tmp_path / "first"
    second = tmp_path / "second"
    first_manifest = generate(first, seed=42)
    second_manifest = generate(second, seed=42)

    first_files = sorted(path.name for path in first.iterdir() if path.is_file())
    second_files = sorted(path.name for path in second.iterdir() if path.is_file())
    assert first_files == second_files
    assert MANIFEST_FILENAME in first_files
    assert all(name.startswith("synthetic_") for name in first_files)

    for name in first_files:
        assert (first / name).read_bytes() == (second / name).read_bytes(), name

    manifest = _manifest_dict(first_manifest)
    assert first_manifest.payload == manifest
    assert manifest == _manifest_dict(second_manifest)
    assert manifest["seed"] == 42
    assert manifest["patterns_per_type"] == 2
    assert manifest["marker"] == SYNTHETIC_MARKER
    assert len(manifest["files"]) == len(first_files) - 1
    assert first_manifest.files[0]["path"] == manifest["files"][0]["path"]

    for entry in manifest["files"]:
        payload = (first / entry["path"]).read_bytes()
        assert entry["sha256"] == hashlib.sha256(payload).hexdigest()

    # Regenerating into the same directory replaces synthetic files with identical bytes.
    generate(first, seed=42)
    for name in first_files:
        assert (first / name).read_bytes() == (second / name).read_bytes(), name


# --------------------------------------------------------------------------- AC2


def test_patterns_match_rules(generated) -> None:
    manifest = _manifest_dict(generated)
    patterns_per_type = manifest["patterns_per_type"]
    bank_files = [entry["path"] for entry in manifest["files"] if entry["doc_type"] == "bank_statement"]
    assert len(bank_files) == 3

    parsed = {name: _read_bank(generated.out_dir / name) for name in bank_files}
    rows = {(name, row.source_row): row for name, file_rows in parsed.items() for row in file_rows}

    for pattern in BANK_PATTERNS:
        for name in bank_files:
            samples = [
                entry
                for entry in manifest["patterns"]
                if entry["pattern"] == pattern and entry["file"] == name
            ]
            positives = [entry for entry in samples if entry["positive"]]
            negatives = [entry for entry in samples if not entry["positive"]]
            assert len(positives) == patterns_per_type, (pattern, name)
            assert len(negatives) == patterns_per_type, (pattern, name)

            for entry in samples:
                sample_rows = [rows[(name, row)] for row in entry["rows"]]
                assert sample_rows, entry
                details = entry["details"]
                if pattern == "PV-01":
                    out_row = next(row for row in sample_rows if row.direction == "out")
                    in_row = next(row for row in sample_rows if row.direction == "in")
                    matched = pv01_matches(
                        out_date=out_row.txn_date,
                        out_amount=out_row.amount,
                        in_date=in_row.txn_date,
                        in_amount=in_row.amount,
                    )
                elif pattern == "PV-02":
                    matched = pv02_matches(sample_rows[0].counterparty, manifest["related_parties"])
                elif pattern == "PV-03":
                    matched = pv03_matches(
                        amount=sample_rows[0].amount,
                        counterparty=sample_rows[0].counterparty,
                        known_counterparties=manifest["known_counterparties"],
                    )
                elif pattern == "PV-04":
                    matched = pv04_matches(
                        personal=details["personal"],
                        linked_entity=details["linked_entity"],
                        known_counterparties=manifest["known_counterparties"],
                        amount=sample_rows[0].amount,
                    )
                else:
                    assert pattern == "PV-05"
                    matched = pv05_matches(
                        txn_date=sample_rows[0].txn_date,
                        amount=sample_rows[0].amount,
                        occurrences=details["occurrences"],
                    )
                assert matched is entry["positive"], (entry["pattern"], entry["file"], entry["note"])

    # PV-06: compare the actual contract files, not just the manifest note.
    contract_files = [entry for entry in manifest["files"] if entry["doc_type"] == "contract"]
    assert len(contract_files) >= 3
    prices: list[Decimal] = []
    for entry in contract_files:
        prices.append(_contract_price(generated.out_dir / entry["path"]))
    ordered = sorted(prices)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    assert median > 0

    pv06_samples = [entry for entry in manifest["patterns"] if entry["pattern"] == "PV-06"]
    assert len(pv06_samples) == 2 * patterns_per_type
    assert any(entry["positive"] for entry in pv06_samples)
    for entry in pv06_samples:
        value = _contract_price(generated.out_dir / entry["file"])
        assert pv06_matches(value=value, median=median) is entry["positive"]
    median_deviation = max(
        abs(_contract_price(generated.out_dir / entry["file"]) - median) / median
        for entry in pv06_samples
        if entry["positive"]
    )
    assert median_deviation > Decimal("0.30")

    # PV-07: the positive visit address really equals the related party's registered address.
    visit_samples = [entry for entry in manifest["patterns"] if entry["pattern"] == "PV-07"]
    assert len(visit_samples) == 2 * patterns_per_type
    for entry in visit_samples:
        address = _visit_address(generated.out_dir / entry["file"])
        assert pv07_matches(address=address, registered_address=RELATED_ADDRESS) is entry["positive"]


def test_patterns_per_type_parameter(tmp_path: Path) -> None:
    manifest = generate(tmp_path / "three", seed=7, patterns_per_type=3)
    payload = _manifest_dict(manifest)
    assert payload["patterns_per_type"] == 3
    bank_files = [entry["path"] for entry in payload["files"] if entry["doc_type"] == "bank_statement"]
    for pattern in BANK_PATTERNS:
        counts = payload["pattern_counts"][pattern]
        for name in bank_files:
            assert counts["per_file"][name]["positive"] == 3
            assert counts["per_file"][name]["negative"] == 3
        assert counts["positive"] == 3 * len(bank_files)
        assert counts["negative"] == 3 * len(bank_files)
    for pattern in ("PV-06", "PV-07"):
        counts = payload["pattern_counts"][pattern]
        assert counts["positive"] == 3
        assert counts["negative"] == 3


def test_cli_writes_manifest(tmp_path: Path) -> None:
    out_dir = tmp_path / "cli"
    assert main(["--out", str(out_dir), "--seed", "7", "--patterns-per-type", "1"]) == 0
    manifest = json.loads((out_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["seed"] == 7
    assert manifest["patterns_per_type"] == 1
    assert (out_dir / "synthetic_bank_a_statement.xlsx").exists()


# --------------------------------------------------------------------------- AC3


def test_marked_synthetic_and_no_personal_data(generated) -> None:
    manifest = _manifest_dict(generated)
    for entry in manifest["files"]:
        path = generated.out_dir / entry["path"]
        text, metadata = _all_text(path)
        assert SYNTHETIC_MARKER in text, entry["path"]
        if metadata:
            assert SYNTHETIC_MARKER in metadata, entry["path"]
        assert not ID_CARD_RE.search(text), entry["path"]
        assert not PHONE_RE.search(text), entry["path"]

    manifest_text = (generated.out_dir / MANIFEST_FILENAME).read_text(encoding="utf-8")
    assert SYNTHETIC_MARKER in manifest_text
    assert not ID_CARD_RE.search(manifest_text)
    assert not PHONE_RE.search(manifest_text)


# --------------------------------------------------------------------------- AC4


def test_balance_break_rows(generated) -> None:
    manifest = _manifest_dict(generated)
    bank_entries = [entry for entry in manifest["files"] if entry["doc_type"] == "bank_statement"]
    assert len(bank_entries) == 3
    for entry in bank_entries:
        rows = _read_bank(generated.out_dir / entry["path"])
        break_rows = entry["balance_break_rows"]
        assert len(break_rows) >= 1, entry["path"]
        assert set(break_rows) <= {row.source_row for row in rows}
        for index in range(1, len(rows)):
            previous, current = rows[index - 1], rows[index]
            expected = previous.balance + _signed(current)
            if current.source_row in break_rows:
                assert current.balance != expected, (entry["path"], current.source_row)
            else:
                assert current.balance == expected, (entry["path"], current.source_row)


# --------------------------------------------------------------------------- edge cases


def test_edge_case_date_formats(generated) -> None:
    manifest = _manifest_dict(generated)
    bank_files = [entry["path"] for entry in manifest["files"] if entry["doc_type"] == "bank_statement"]
    corpus_text = "\n".join(_all_text(generated.out_dir / name)[0] for name in bank_files)
    for expected in ("2024/1/5", "20240105", "2024年1月5日"):
        assert expected in corpus_text, expected
    for name in bank_files:
        text, _ = _all_text(generated.out_dir / name)
        styles = set()
        for token in ("2024/1/5", "20240105", "2024年1月5日", "2024/1/7", "2024年1月6日"):
            if token in text:
                styles.add("slash" if "/" in token else ("chinese" if "年" in token else "compact"))
        assert len(styles) >= 2, (name, styles)


def test_edge_case_amount_formats(generated) -> None:
    manifest = _manifest_dict(generated)
    bank_files = [entry["path"] for entry in manifest["files"] if entry["doc_type"] == "bank_statement"]
    text = "\n".join(_all_text(generated.out_dir / name)[0] for name in bank_files)
    assert THOUSANDS_RE.search(text)
    assert FULL_WIDTH_RE.search(text)
    assert re.search(r"-\d[\d,]*\.\d{2}", text)


def test_edge_case_long_name_and_rare_character(generated) -> None:
    manifest = _manifest_dict(generated)
    bank_files = [entry["path"] for entry in manifest["files"] if entry["doc_type"] == "bank_statement"]
    rows = [row for name in bank_files for row in _read_bank(generated.out_dir / name)]
    assert any(len(row.counterparty) > 200 for row in rows)
    assert any("龘" in row.counterparty for row in rows)

    edge = manifest["edge_cases"]
    assert edge["long_counterparty"]["length"] > 200
    assert "龘" in edge["rare_character"]["value"]


def test_cleanup_only_synthetic_files(tmp_path: Path) -> None:
    out_dir = tmp_path / "existing"
    out_dir.mkdir()
    keep = out_dir / "keep_me.txt"
    keep.write_text("do not delete", encoding="utf-8")
    stale = out_dir / "synthetic_stale.txt"
    stale.write_text("old synthetic output", encoding="utf-8")
    nested = out_dir / "nested"
    nested.mkdir()
    nested_note = nested / "note.txt"
    nested_note.write_text("also keep", encoding="utf-8")

    generate(out_dir, seed=42, patterns_per_type=1)

    assert keep.read_text(encoding="utf-8") == "do not delete"
    assert nested_note.read_text(encoding="utf-8") == "also keep"
    assert not stale.exists()
    for path in out_dir.iterdir():
        if path.is_file() and path.name != keep.name:
            assert path.name.startswith("synthetic_")
    assert (out_dir / MANIFEST_FILENAME).exists()
