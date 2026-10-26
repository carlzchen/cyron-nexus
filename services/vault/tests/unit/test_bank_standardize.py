"""Unit tests for bank statement standardisation (AC1 known template, AC3, edge cases 18/19).

No database and no MinIO: the pure mapping/normalisation/pairing functions are exercised directly.
"""

from __future__ import annotations

import datetime
import io
import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from openpyxl import Workbook

from nexus_common.errors import NexusError
from nexus_common.llm import FakeLLM, set_document_org_lookup
from nexus_common.models import Document
from nexus_vault.service.bank import TxnView, is_internal_transfer_pair, suggest_mapping
from nexus_vault.service.mappings import detect_template, normalised_mapping
from nexus_vault.service.normalize import (
    MappingError,
    check_balance_continuity,
    parse_datetime,
    parse_decimal,
    standardize,
)
from nexus_vault.service.sheet import read_sheet

ORG_ID = uuid.uuid4()

CMB_TITLE = "招商银行交易流水明细"
CMB_HEADER = ["交易日期", "交易金额", "余额", "对方户名", "对方账号", "摘要"]


def _cmb_rows(transactions: list[list[Any]], *, title: str | None = CMB_TITLE) -> list[list[Any]]:
    rows: list[list[Any]] = []
    if title is not None:
        rows.append([title])
    rows.append(CMB_HEADER)
    rows.extend(transactions)
    return rows


def _xlsx(rows: list[list[Any]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def _document_org() -> Iterator[None]:
    set_document_org_lookup(lambda _: ORG_ID)
    yield
    set_document_org_lookup(None)


# --- AC1: built-in CMB template ----------------------------------------------------------------


def test_known_bank_mapping() -> None:
    rows = _cmb_rows(
        [
            ["2024/1/5", 1000.00, 51000.00, "甲公司", "6222021234567890", "货款"],
            ["2024/1/6", -250.50, 50749.50, "乙公司", "6228480000001111", "服务费"],
        ]
    )
    sheet = read_sheet(_xlsx(rows), mime_type="", filename="cmb.xlsx")
    detected = detect_template(sheet.rows)
    assert detected is not None
    template, header_index = detected
    assert template.bank_code == "cmb"
    assert header_index == 1  # the export title line is above the header

    drafts = standardize(sheet.rows, normalised_mapping(template.mapping))
    assert len(drafts) == 2
    assert drafts[0].direction == "in"
    assert drafts[0].amount == Decimal("1000.00")
    assert drafts[0].balance == Decimal("51000.00")
    assert drafts[1].direction == "out"
    assert drafts[1].amount == Decimal("250.50")
    assert drafts[0].counterparty_account == "6222021234567890"


def test_known_bank_mapping_csv() -> None:
    rows = _cmb_rows([["2024年1月5日", "1000.00", "1000.00", "甲公司", "6222", "货款"]], title=None)
    text = "\n".join(",".join(str(cell) for cell in row) for row in rows)
    sheet = read_sheet(text.encode("utf-8"), mime_type="text/csv", filename="cmb.csv")
    detected = detect_template(sheet.rows)
    assert detected is not None
    draft = standardize(sheet.rows, normalised_mapping(detected[0].mapping))[0]
    assert draft.txn_at == datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)


def test_icbc_debit_credit_template() -> None:
    rows = [
        ["记账日期", "借方发生额", "贷方发生额", "余额", "对方户名", "对方账号", "摘要"],
        ["2024-01-05", "1,200.00", "", "8,800.00", "甲公司", "6222", "付款"],
        ["2024-01-06", "", "50.00", "8,850.00", "乙公司", "6223", "收款"],
    ]
    detected = detect_template(rows)
    assert detected is not None
    assert detected[0].bank_code == "icbc"
    drafts = standardize(rows, normalised_mapping(detected[0].mapping))
    assert [draft.direction for draft in drafts] == ["out", "in"]
    assert drafts[0].amount == Decimal("1200.00")


# --- AC2: unknown format -> LLM proposal (unit: the suggestion itself) --------------------------


def test_unknown_format_proposed() -> None:
    rows = [
        ["日期", "金额", "对方", "备注"],
        ["2024.01.05", "-100", "甲公司", "付款"],
        ["2024.01.06", "+200", "乙公司", "收款"],
    ]
    assert detect_template(rows) is None
    document = Document(id=uuid.uuid4())
    with FakeLLM.installed() as fake:
        fake.add(
            "map_columns",
            {
                "header_row": 1,
                "columns": {
                    "txn_at": "日期",
                    "amount": "金额",
                    "counterparty_name": "对方",
                    "summary": "备注",
                },
                "date_formats": ["%Y.%m.%d"],
            },
        )
        proposed = suggest_mapping(rows, document=document, org_id=ORG_ID)
    assert proposed["columns"]["txn_at"] == "日期"
    assert proposed["columns"]["amount"] == "金额"
    assert proposed["columns"]["counterparty_name"] == "对方"
    assert len(fake.calls) == 1
    assert "deepseek" not in fake.calls[0]["model"]

    drafts = standardize(rows, proposed)
    assert [draft.direction for draft in drafts] == ["out", "in"]


def test_unknown_format_rejects_incomplete_llm_mapping() -> None:
    rows = [["日期", "金额"], ["2024-01-05", "10"]]
    with FakeLLM.installed() as fake:
        fake.add("map_columns", {"columns": {"txn_at": "日期", "counterparty_name": "对方"}})
        with pytest.raises(NexusError) as error:
            suggest_mapping(rows, document=Document(id=uuid.uuid4()), org_id=ORG_ID)
    assert error.value.code == "INVALID_BANK_MAPPING"


# --- edge case 18: date / amount formats ---------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2024/1/5", datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
        ("2024-01-05", datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
        ("20240105", datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
        ("2024年1月5日", datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
        ("2024.01.05", datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
        ("２０２４年１月５日", datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
        ("2024/1/5 10:30:00", datetime.datetime(2024, 1, 5, 10, 30, tzinfo=datetime.UTC)),
        (datetime.date(2024, 1, 5), datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
        # xlsx cells sometimes come through as an 8-digit number
        (20240105, datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
        # Excel serial number for 2024-01-05
        (45296, datetime.datetime(2024, 1, 5, tzinfo=datetime.UTC)),
    ],
)
def test_date_formats(value: Any, expected: datetime.datetime) -> None:
    assert parse_datetime(value) == expected


def test_mixed_date_formats_in_one_statement() -> None:
    rows = _cmb_rows(
        [
            ["2024/1/5", "10", "10", "甲", "6222", "a"],
            ["20240106", "10", "20", "甲", "6222", "b"],
            ["2024年1月7日", "10", "30", "甲", "6222", "c"],
        ]
    )
    drafts = standardize(rows, normalised_mapping(detect_template(rows)[0].mapping))  # type: ignore[index]
    assert [draft.txn_at.day for draft in drafts] == [5, 6, 7]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1,234.56", Decimal("1234.56")),
        ("（1,234.56）", Decimal("-1234.56")),
        ("－1，234.56", Decimal("-1234.56")),
        ("￥1,000", Decimal("1000")),
        ("1 234.50", Decimal("1234.50")),
        ("-250", Decimal("-250")),
        ("1,234.56元", Decimal("1234.56")),
        (1234.5, Decimal("1234.5")),
        (None, None),
        ("", None),
        ("not-a-number", None),
    ],
)
def test_amount_formats(raw: Any, expected: Decimal | None) -> None:
    assert parse_decimal(raw) == expected


def test_decimal_never_float() -> None:
    rows = _cmb_rows([["2024/1/5", "0.10", "0.30", "甲", "6222", "a"]])
    draft = standardize(rows, normalised_mapping(detect_template(rows)[0].mapping))[0]  # type: ignore[index]
    assert isinstance(draft.amount, Decimal)
    assert draft.amount == Decimal("0.10")


# --- AC3: balance continuity ---------------------------------------------------------------------


def test_balance_break_flagged() -> None:
    rows = _cmb_rows(
        [
            ["2024/1/1", "100", "1000", "甲", "6222", "a"],
            ["2024/1/2", "-50", "950", "甲", "6222", "b"],
            ["2024/1/3", "-10", "941", "甲", "6222", "c"],  # expected 940
            ["2024/1/4", "20", "962", "甲", "6222", "d"],  # expected 961
            ["2024/1/5", "-5", "956", "甲", "6222", "e"],  # expected 957
            ["2024/1/6", "1", "957", "甲", "6222", "f"],
        ]
    )
    drafts = standardize(rows, normalised_mapping(detect_template(rows)[0].mapping))  # type: ignore[index]
    breaks = check_balance_continuity(drafts)
    assert breaks == 3
    assert [draft.balance_ok for draft in drafts] == [True, True, False, False, False, True]
    assert len(drafts) == 6  # discontinuous rows are kept, never dropped


def test_balance_continuity_without_balance_column() -> None:
    drafts = [
        _draft(Decimal("10"), "in", None),
        _draft(Decimal("10"), "out", None),
    ]
    assert check_balance_continuity(drafts) == 0


def _draft(amount: Decimal, direction: str, balance: Decimal | None) -> Any:
    from nexus_vault.service.normalize import TxnDraft

    return TxnDraft(
        source_row=1,
        txn_at=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
        amount=amount,
        direction=direction,
        balance=balance,
    )


# --- edge case 19: internal transfer pairing ----------------------------------------------------


def _view(
    *,
    account_id: uuid.UUID,
    account_hash: str,
    direction: str,
    amount: str,
    counterparty_hash: str | None,
    txn_at: datetime.datetime,
    paired: uuid.UUID | None = None,
) -> TxnView:
    return TxnView(
        id=uuid.uuid4(),
        account_id=account_id,
        account_no_hash=account_hash,
        direction=direction,
        amount=Decimal(amount),
        txn_at=txn_at,
        paired_txn_id=paired,
        counterparty_acct_hash=counterparty_hash,
    )


def test_pairing_dedupes() -> None:
    account_a, account_b = uuid.uuid4(), uuid.uuid4()
    day = datetime.datetime(2024, 1, 5, 9, 0, tzinfo=datetime.UTC)
    out_a = _view(
        account_id=account_a,
        account_hash="hash-a",
        direction="out",
        amount="10000",
        counterparty_hash="hash-b",
        txn_at=day,
    )
    in_b = _view(
        account_id=account_b,
        account_hash="hash-b",
        direction="in",
        amount="10000",
        counterparty_hash="hash-a",
        txn_at=day + datetime.timedelta(hours=1),
    )
    assert is_internal_transfer_pair(out_a, in_b)
    assert not is_internal_transfer_pair(out_a, out_a)
    # same account, same direction, wrong amount, too far apart, wrong counterparty, already paired
    assert not is_internal_transfer_pair(
        out_a,
        _view(
            account_id=account_a,
            account_hash="hash-a",
            direction="in",
            amount="10000",
            counterparty_hash="hash-a",
            txn_at=day,
        ),
    )
    assert not is_internal_transfer_pair(
        out_a,
        _view(
            account_id=account_b,
            account_hash="hash-b",
            direction="out",
            amount="10000",
            counterparty_hash="hash-a",
            txn_at=day,
        ),
    )
    assert not is_internal_transfer_pair(
        out_a,
        _view(
            account_id=account_b,
            account_hash="hash-b",
            direction="in",
            amount="9999",
            counterparty_hash="hash-a",
            txn_at=day,
        ),
    )
    assert not is_internal_transfer_pair(
        out_a,
        _view(
            account_id=account_b,
            account_hash="hash-b",
            direction="in",
            amount="10000",
            counterparty_hash="hash-a",
            txn_at=day + datetime.timedelta(days=6),
        ),
    )
    assert not is_internal_transfer_pair(
        out_a,
        _view(
            account_id=account_b,
            account_hash="hash-b",
            direction="in",
            amount="10000",
            counterparty_hash="hash-c",
            txn_at=day,
        ),
    )
    assert not is_internal_transfer_pair(
        out_a,
        _view(
            account_id=account_b,
            account_hash="hash-b",
            direction="in",
            amount="10000",
            counterparty_hash="hash-a",
            txn_at=day,
            paired=uuid.uuid4(),
        ),
    )


# --- edge case: blank / total / footer / repeated header rows -----------------------------------


def test_skips_blank_total_and_footer_rows() -> None:
    rows = _cmb_rows(
        [
            ["2024/1/1", "100", "100", "甲", "6222", "a"],
            ["", "", "", "", "", ""],
            ["合计", "", "100", "", "", ""],
            ["第 1 页 共 2 页", "", "", "", "", ""],
            list(CMB_HEADER),  # repeated header
            ["2024/1/2", "50", "150", "乙", "6223", "b"],
        ]
    )
    drafts = standardize(rows, normalised_mapping(detect_template(rows)[0].mapping))  # type: ignore[index]
    assert len(drafts) == 2
    assert [draft.source_row for draft in drafts] == [3, 8]


# --- edge case: unparseable row -> whole batch rejected -----------------------------------------


def test_invalid_date_reports_row_and_writes_nothing() -> None:
    rows = _cmb_rows(
        [
            ["2024/1/1", "100", "100", "甲", "6222", "a"],
            ["2024-13-45", "100", "200", "甲", "6222", "b"],
        ]
    )
    with pytest.raises(MappingError) as error:
        standardize(rows, normalised_mapping(detect_template(rows)[0].mapping))  # type: ignore[index]
    assert error.value.code == "INVALID_BANK_MAPPING"
    assert any("row 4" in message for message in error.value.errors)
