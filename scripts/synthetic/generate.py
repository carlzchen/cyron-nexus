"""Generate a deterministic, clearly-labelled synthetic private-document corpus (T35).

Usage::

    python -m scripts.synthetic.generate --out /tmp/synthetic --seed 42

The corpus is used by the E9 evaluation dataset and by the private-document demo. Every file name
starts with ``synthetic_`` and every document carries the ``合成数据`` marker on its first page and in
its metadata. No real company, person, ID number or phone number is used.

Planted patterns (the rule ids are the ones defined in ``planning/spec.md`` section 14.5)::

    PV-01  offsetting flows: an out-payment and an in-receipt for the same counterparty within
           5 business days, amounts within 5% (the positive samples use 3% and 2 business days)
    PV-02  related-party fund transfers
    PV-03  large unusual single transaction (> CNY 1,000,000) with an unknown counterparty
    PV-04  personal account settling goods payments for a known customer/supplier
    PV-05  large, low-frequency transaction within 15 days of the period end
    PV-06  contract unit price deviating from the same-subject median by more than 30%
    PV-07  visit-record address equal to a related party's registered address

Each bank statement contains ``patterns_per_type`` positive and ``patterns_per_type`` negative
samples of PV-01..PV-05. Contract and visit samples are generated once each. ``--patterns-per-type``
defaults to 2; the E9 dataset calls it with 20.

The generator is byte-for-byte reproducible for a fixed seed: XLSX/DOCX core properties use a fixed
timestamp and the PDF writer normalises MuPDF's randomly generated trailer /ID.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import unicodedata
import zipfile
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pymupdf
from docx import Document
from docx.shared import Pt
from openpyxl import Workbook
from openpyxl.styles import Font

SYNTHETIC_MARKER = "合成数据"
MANIFEST_FILENAME = "synthetic_manifest.json"
GENERATOR_NAME = "scripts.synthetic.generate"
SCHEMA_VERSION = 1
FIXED_TIMESTAMP = datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC)
PERIOD_END = date(2024, 12, 31)

PV01_AMOUNT_THRESHOLD = Decimal("0.05")
PV01_WINDOW_BUSINESS_DAYS = 5
PV03_AMOUNT_THRESHOLD = Decimal("1000000")
PV04_MIN_AMOUNT = Decimal("50000")
PV05_AMOUNT_THRESHOLD = Decimal("1000000")
PV05_PERIOD_END_DAYS = 15
PV06_MAX_DEVIATION = Decimal("0.30")

ISSUER = "合成示例科技股份有限公司"
ISSUER_ACCOUNT = "6222-0000-0000-A001"
ISSUER_ACCOUNT_B = "6222-0000-0000-B001"
ISSUER_ACCOUNT_C = "6222-0000-0000-C001"
RELATED_PARTIES: tuple[str, ...] = (
    "合成控股集团有限公司",
    "合成实际控制人甲",
    "合成董事乙",
    "合成关联方丙有限公司",
)
CUSTOMERS: tuple[str, ...] = ("合成客户甲有限公司", "合成客户乙有限公司")
SUPPLIERS: tuple[str, ...] = ("合成供应商甲有限公司", "合成供应商乙有限公司")
RELATED_ADDRESS = "合成省合成市合成区合成路88号"
UNRELATED_ADDRESS = "合成省合成市另一区另一路99号"
RELATED_ADDRESS_OWNER = "合成关联方丙有限公司"

CONTRACT_SUBJECT = "合成规格A产品"
CONTRACT_BASELINE_PRICES: tuple[Decimal, ...] = (
    Decimal("100.00"),
    Decimal("102.00"),
    Decimal("98.00"),
)
CONTRACT_OUTLIER_PRICE = Decimal("200.00")
CONTRACT_NORMAL_SAMPLE_PRICE = Decimal("105.00")
CONTRACT_CREDIT_DAYS = 60
CONTRACT_SETTLEMENT = "银行转账"

LONG_COUNTERPARTY = "合成超长对手方名称" * 24
RARE_CHARACTER_COUNTERPARTY = "合成龘业有限公司"
FULL_WIDTH_AMOUNT = "＋１，２００．００"

FULL_WIDTH_RE = re.compile(r"[０-９Ａ-Ｚａ-ｚ，．＋－]")
THOUSANDS_RE = re.compile(r"\d,\d{3}")
PDF_ID_RE = re.compile(rb"/ID\s*\[[^\]]*\]")
CORE_MODIFIED_RE = re.compile(rb"(<dcterms:modified[^>]*>)[^<]+(</dcterms:modified>)")


# --------------------------------------------------------------------------- pure rule predicates


def business_days_between(start: date, end: date) -> int:
    """Number of Monday-Friday days strictly between ``start`` and ``end``."""
    if end < start:
        start, end = end, start
    days = 0
    current = start
    while current < end:
        current += timedelta(days=1)
        if current.weekday() < 5:
            days += 1
    return days


def add_business_days(start: date, days: int) -> date:
    """Move ``days`` business days from ``start`` (negative values move backwards)."""
    step = 1 if days >= 0 else -1
    remaining = abs(days)
    current = start
    while remaining:
        current += timedelta(days=step)
        if current.weekday() < 5:
            remaining -= 1
    return current


def pv01_matches(
    *,
    out_date: date,
    out_amount: Decimal,
    in_date: date,
    in_amount: Decimal,
    window_days: int = PV01_WINDOW_BUSINESS_DAYS,
    ratio_threshold: Decimal = PV01_AMOUNT_THRESHOLD,
) -> bool:
    """PV-01: opposite flows for one counterparty inside a business-day window and amount band."""
    larger = max(out_amount, in_amount)
    if larger <= 0:
        return False
    difference = abs(out_amount - in_amount) / larger
    return business_days_between(out_date, in_date) <= window_days and difference <= ratio_threshold


def pv02_matches(counterparty: str, related_parties: Collection[str]) -> bool:
    """PV-02: the counterparty is a disclosed related party (or an issuer-side person)."""
    return _normalise_name(counterparty) in {_normalise_name(name) for name in related_parties}


def pv03_matches(
    *,
    amount: Decimal,
    counterparty: str,
    known_counterparties: Collection[str],
    threshold: Decimal = PV03_AMOUNT_THRESHOLD,
) -> bool:
    """PV-03: single amount over the threshold to a counterparty outside the known lists."""
    return amount > threshold and _normalise_name(counterparty) not in {
        _normalise_name(name) for name in known_counterparties
    }


def pv04_matches(
    *,
    personal: bool,
    linked_entity: str | None,
    known_counterparties: Collection[str],
    amount: Decimal,
    min_amount: Decimal = PV04_MIN_AMOUNT,
) -> bool:
    """PV-04: a personal account settles goods payments for a known customer/supplier."""
    return (
        personal
        and linked_entity is not None
        and _normalise_name(linked_entity) in {_normalise_name(name) for name in known_counterparties}
        and amount > min_amount
    )


def pv05_matches(
    *,
    txn_date: date,
    amount: Decimal,
    occurrences: int,
    period_end: date = PERIOD_END,
    days: int = PV05_PERIOD_END_DAYS,
    threshold: Decimal = PV05_AMOUNT_THRESHOLD,
    max_occurrences: int = 2,
) -> bool:
    """PV-05: large, low-frequency transaction near the balance-sheet date."""
    return abs((txn_date - period_end).days) <= days and amount > threshold and occurrences <= max_occurrences


def pv06_matches(
    *,
    value: Decimal,
    median: Decimal,
    max_deviation: Decimal = PV06_MAX_DEVIATION,
) -> bool:
    """PV-06: |value - median| / median is greater than the configured deviation."""
    if median <= 0:
        return False
    return abs(value - median) / median > max_deviation


def pv07_matches(*, address: str, registered_address: str) -> bool:
    """PV-07: a visit address equals a registered address after normalisation."""
    return _normalise_address(address) == _normalise_address(registered_address)


def _normalise_name(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))


def _normalise_address(value: str) -> str:
    text = unicodedata.normalize("NFKC", value)
    text = re.sub(r"\s+", "", text)
    return text.rstrip("省市县区街道")


def _median_decimal(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / Decimal(2)


# --------------------------------------------------------------------------- synthetic records


Direction = Literal["in", "out"]
BankKind = Literal["xlsx", "csv"]


@dataclass
class Txn:
    txn_id: str
    txn_date: date
    direction: Direction
    amount: Decimal
    counterparty: str
    account: str
    summary: str
    personal: bool = False
    linked_entity: str | None = None
    date_text_override: str | None = None
    amount_text_override: str | None = None


@dataclass(frozen=True)
class BankRow:
    txn: Txn
    source_row: int
    data_row: int
    balance: Decimal
    balance_ok: bool
    signed_amount: Decimal


@dataclass(frozen=True)
class BankFormat:
    key: str
    filename: str
    kind: BankKind
    date_style: Literal["compact", "slash", "chinese"]
    amount_style: Literal["debit_credit", "signed", "direction"]
    header_rows: int
    note: str


BANK_FORMATS: tuple[BankFormat, ...] = (
    BankFormat(
        key="a",
        filename="synthetic_bank_a_statement.xlsx",
        kind="xlsx",
        date_style="compact",
        amount_style="debit_credit",
        header_rows=4,
        note="A 银行（xlsx）：借贷分列，日期 20240105，金额带千分位。",
    ),
    BankFormat(
        key="b",
        filename="synthetic_bank_b_statement.csv",
        kind="csv",
        date_style="slash",
        amount_style="signed",
        header_rows=3,
        note="B 银行（csv）：单列带符号金额，日期 2024/1/5。",
    ),
    BankFormat(
        key="c",
        filename="synthetic_bank_c_statement.xlsx",
        kind="xlsx",
        date_style="chinese",
        amount_style="direction",
        header_rows=3,
        note="C 银行（xlsx）：收入/支出方向列，日期 2024年1月5日，含全角字符。",
    ),
)


@dataclass(frozen=True)
class PatternSample:
    pattern: str
    file: str
    positive: bool
    txn_ids: tuple[str, ...] = ()
    note: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ManifestFile:
    path: str
    sha256: str
    doc_type: str
    planted: tuple[str, ...]
    positive: bool
    note: str
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SyntheticManifest:
    """The result of :func:`generate`; ``payload`` is the exact ``synthetic_manifest.json`` body."""

    seed: int
    patterns_per_type: int
    out_dir: Path
    files: tuple[dict[str, Any], ...]
    patterns: tuple[PatternSample, ...]
    payload: dict[str, Any]

    @property
    def manifest_path(self) -> Path:
        return self.out_dir / MANIFEST_FILENAME


# --------------------------------------------------------------------------- bank statements


def _known_counterparties(patterns_per_type: int) -> frozenset[str]:
    period_end_suppliers = tuple(f"合成期末供应商P05-{index + 1:02d}" for index in range(patterns_per_type))
    return frozenset(CUSTOMERS + SUPPLIERS + period_end_suppliers)


def _build_bank(
    fmt: BankFormat,
    patterns_per_type: int,
    known_counterparties: Collection[str],
) -> tuple[list[BankRow], list[PatternSample], dict[str, Any]]:
    txns: list[Txn] = []
    samples: list[PatternSample] = []
    sequence = 0

    def add(
        *,
        moment: date,
        direction: Direction,
        amount: Decimal,
        counterparty: str,
        summary: str,
        personal: bool = False,
        linked_entity: str | None = None,
        date_text_override: str | None = None,
        amount_text_override: str | None = None,
    ) -> str:
        nonlocal sequence
        sequence += 1
        txn_id = f"{fmt.key.upper()}-{sequence:04d}"
        txns.append(
            Txn(
                txn_id=txn_id,
                txn_date=moment,
                direction=direction,
                amount=amount,
                counterparty=counterparty,
                account=f"6222-0000-0000-{fmt.key.upper()}{sequence:03d}",
                summary=summary,
                personal=personal,
                linked_entity=linked_entity,
                date_text_override=date_text_override,
                amount_text_override=amount_text_override,
            )
        )
        return txn_id

    # Ordinary transactions. These also carry the required date/amount/name edge cases.
    add(
        moment=date(2024, 1, 5),
        direction="in",
        amount=Decimal("12000.00"),
        counterparty=CUSTOMERS[0],
        summary="常规货款",
    )
    add(
        moment=date(2024, 1, 5),
        direction="out",
        amount=Decimal("8000.00"),
        counterparty=SUPPLIERS[0],
        summary="常规采购款",
        date_text_override=_mixed_date_override(fmt),
    )
    add(
        moment=date(2024, 6, 10),
        direction="in",
        amount=Decimal("150000.00"),
        counterparty=CUSTOMERS[1],
        summary="常规货款",
    )
    add(
        moment=date(2024, 10, 10),
        direction="in",
        amount=Decimal("1234.56"),
        counterparty=LONG_COUNTERPARTY,
        summary="超长名称边界样本",
    )
    add(
        moment=date(2024, 10, 11),
        direction="in",
        amount=Decimal("2345.67"),
        counterparty=RARE_CHARACTER_COUNTERPARTY,
        summary="生僻字边界样本",
    )
    add(
        moment=date(2024, 11, 20),
        direction="out",
        amount=Decimal("45000.00"),
        counterparty=SUPPLIERS[1],
        summary="常规采购款",
    )
    add(
        moment=date(2024, 11, 21),
        direction="in",
        amount=Decimal("1200.00"),
        counterparty=CUSTOMERS[0],
        summary="全角字符样本：＋１，２００．００元",
        amount_text_override=FULL_WIDTH_AMOUNT,
    )

    for index in range(patterns_per_type):
        label = index + 1
        # PV-01 positive: same counterparty, 2 business days apart, 3% amount difference.
        pv01_date = date(2024, 2, 5) + timedelta(days=index * 10)
        pv01_counterparty = f"合成对冲对手方P01P-{label:02d}"
        out_id = add(
            moment=pv01_date,
            direction="out",
            amount=Decimal("500000.00"),
            counterparty=pv01_counterparty,
            summary="对冲付款",
        )
        in_id = add(
            moment=add_business_days(pv01_date, 2),
            direction="in",
            amount=Decimal("515000.00"),
            counterparty=pv01_counterparty,
            summary="对冲回款",
        )
        samples.append(
            PatternSample(
                pattern="PV-01",
                file=fmt.filename,
                positive=True,
                txn_ids=(out_id, in_id),
                note="同一对手方 2 个工作日内付款与回款，金额差 3%（阈值 5%、5 个工作日）。",
                details=_pv01_details(
                    pv01_date, Decimal("500000.00"), add_business_days(pv01_date, 2), Decimal("515000.00")
                ),
            )
        )

        # PV-01 negative: the amount gap is fine but 7 business days is outside the 5-day window.
        negative_date = date(2024, 3, 4) + timedelta(days=index * 10)
        negative_counterparty = f"合成对冲对手方P01N-{label:02d}"
        out_id = add(
            moment=negative_date,
            direction="out",
            amount=Decimal("500000.00"),
            counterparty=negative_counterparty,
            summary="对冲付款（负样本）",
        )
        in_date = add_business_days(negative_date, 7)
        in_id = add(
            moment=in_date,
            direction="in",
            amount=Decimal("515000.00"),
            counterparty=negative_counterparty,
            summary="对冲回款（负样本）",
        )
        samples.append(
            PatternSample(
                pattern="PV-01",
                file=fmt.filename,
                positive=False,
                txn_ids=(out_id, in_id),
                note="金额差 3% 但间隔 7 个工作日，超过 5 个工作日窗口。",
                details=_pv01_details(negative_date, Decimal("500000.00"), in_date, Decimal("515000.00")),
            )
        )

        # PV-02: related-party fund transfers.
        related_party = RELATED_PARTIES[index % len(RELATED_PARTIES)]
        txn_id = add(
            moment=date(2024, 4, 1) + timedelta(days=index * 7),
            direction="out",
            amount=Decimal("300000.00"),
            counterparty=related_party,
            summary="关联方资金往来",
        )
        samples.append(
            PatternSample(
                pattern="PV-02",
                file=fmt.filename,
                positive=True,
                txn_ids=(txn_id,),
                note=f"交易对手 {related_party} 属于关联方清单。",
                details={"related_party": related_party, "amount": "300000.00"},
            )
        )
        unrelated = f"合成无关方P02N-{label:02d}"
        txn_id = add(
            moment=date(2024, 5, 6) + timedelta(days=index * 7),
            direction="out",
            amount=Decimal("300000.00"),
            counterparty=unrelated,
            summary="非关联方资金往来（负样本）",
        )
        samples.append(
            PatternSample(
                pattern="PV-02",
                file=fmt.filename,
                positive=False,
                txn_ids=(txn_id,),
                note=f"交易对手 {unrelated} 不在关联方清单。",
                details={"related_party": None, "amount": "300000.00"},
            )
        )

        # PV-03: large unusual flows to unknown counterparties.
        pv03_counterparty = f"合成未知大额对手方P03P-{label:02d}"
        txn_id = add(
            moment=date(2024, 6, 3) + timedelta(days=index * 7),
            direction="out",
            amount=Decimal("2500000.00"),
            counterparty=pv03_counterparty,
            summary="异常大额付款",
        )
        samples.append(
            PatternSample(
                pattern="PV-03",
                file=fmt.filename,
                positive=True,
                txn_ids=(txn_id,),
                note="单笔 2,500,000 元，对手方不在已知客户供应商清单。",
                details={
                    "amount": "2500000.00",
                    "threshold": "1000000",
                    "known_counterparty": False,
                },
            )
        )
        pv03_negative = f"合成未知小额对手方P03N-{label:02d}"
        txn_id = add(
            moment=date(2024, 7, 1) + timedelta(days=index * 7),
            direction="out",
            amount=Decimal("800000.00"),
            counterparty=pv03_negative,
            summary="未达大额阈值（负样本）",
        )
        samples.append(
            PatternSample(
                pattern="PV-03",
                file=fmt.filename,
                positive=False,
                txn_ids=(txn_id,),
                note="单笔 800,000 元，低于 1,000,000 元阈值。",
                details={
                    "amount": "800000.00",
                    "threshold": "1000000",
                    "known_counterparty": False,
                },
            )
        )

        # PV-04: personal account settling goods payments for a known customer.
        linked_customer = CUSTOMERS[index % len(CUSTOMERS)]
        personal_name = f"合成个人账户P04P-{label:02d}"
        txn_id = add(
            moment=date(2024, 8, 5) + timedelta(days=index * 7),
            direction="in",
            amount=Decimal("120000.00"),
            counterparty=personal_name,
            summary=f"个人账户代收货款（对应 {linked_customer}）",
            personal=True,
            linked_entity=linked_customer,
        )
        samples.append(
            PatternSample(
                pattern="PV-04",
                file=fmt.filename,
                positive=True,
                txn_ids=(txn_id,),
                note=f"个人账户 {personal_name} 替客户 {linked_customer} 支付货款 120,000 元。",
                details={
                    "personal": True,
                    "linked_entity": linked_customer,
                    "amount": "120000.00",
                },
            )
        )
        personal_negative = f"合成个人账户P04N-{label:02d}"
        txn_id = add(
            moment=date(2024, 9, 2) + timedelta(days=index * 7),
            direction="in",
            amount=Decimal("120000.00"),
            counterparty=personal_negative,
            summary="个人账户往来，无法对应客户供应商（负样本）",
            personal=True,
            linked_entity=None,
        )
        samples.append(
            PatternSample(
                pattern="PV-04",
                file=fmt.filename,
                positive=False,
                txn_ids=(txn_id,),
                note="个人账户但与已知客户/供应商无关。",
                details={"personal": True, "linked_entity": None, "amount": "120000.00"},
            )
        )

        # PV-05: period-end spike. The positive counterparty is a known supplier so PV-03 does not
        # also fire; each positive uses its own supplier to stay low-frequency in the window.
        period_end_counterparty = f"合成期末供应商P05-{label:02d}"
        txn_id = add(
            moment=date(2024, 12, 20) + timedelta(days=index),
            direction="out",
            amount=Decimal("1500000.00"),
            counterparty=period_end_counterparty,
            summary="期末大额低频付款",
        )
        samples.append(
            PatternSample(
                pattern="PV-05",
                file=fmt.filename,
                positive=True,
                txn_ids=(txn_id,),
                note="2024-12-31 前后 15 天内单笔 1,500,000 元且该对手方窗口内仅 1 笔。",
                details={
                    "txn_date": (date(2024, 12, 20) + timedelta(days=index)).isoformat(),
                    "period_end": PERIOD_END.isoformat(),
                    "amount": "1500000.00",
                    "occurrences": 1,
                },
            )
        )
        txn_id = add(
            moment=date(2024, 6, 15) + timedelta(days=index),
            direction="out",
            amount=Decimal("1500000.00"),
            counterparty=SUPPLIERS[index % len(SUPPLIERS)],
            summary="非期末大额付款（负样本）",
        )
        samples.append(
            PatternSample(
                pattern="PV-05",
                file=fmt.filename,
                positive=False,
                txn_ids=(txn_id,),
                note="金额相同但发生在 2024-06，距期末超过 15 天。",
                details={
                    "txn_date": (date(2024, 6, 15) + timedelta(days=index)).isoformat(),
                    "period_end": PERIOD_END.isoformat(),
                    "amount": "1500000.00",
                    "occurrences": 1,
                },
            )
        )

    ordered = sorted(txns, key=lambda txn: (txn.txn_date, txn.txn_id))
    opening = Decimal("8000000.00")
    break_txn_id = next(txn.txn_id for txn in ordered if txn.txn_date == date(2024, 6, 10))
    rows: list[BankRow] = []
    balance = opening
    break_rows: list[int] = []
    for index, txn in enumerate(ordered):
        signed = txn.amount if txn.direction == "in" else -txn.amount
        balance += signed
        balance_ok = True
        if txn.txn_id == break_txn_id:
            balance += Decimal("123.45")
            balance_ok = False
            break_rows.append(fmt.header_rows + index + 1)
        rows.append(
            BankRow(
                txn=txn,
                source_row=fmt.header_rows + index + 1,
                data_row=index + 1,
                balance=balance,
                balance_ok=balance_ok,
                signed_amount=signed,
            )
        )

    meta: dict[str, Any] = {
        "format": fmt.key,
        "kind": fmt.kind,
        "date_style": fmt.date_style,
        "amount_style": fmt.amount_style,
        "header_rows": fmt.header_rows,
        "opening_balance": f"{opening:.2f}",
        "row_by_txn": {row.txn.txn_id: row.source_row for row in rows},
        "balance_break_rows": break_rows,
        "balance_break_txn_ids": [break_txn_id],
        "note": fmt.note,
    }
    return rows, samples, meta


def _mixed_date_override(fmt: BankFormat) -> str:
    if fmt.date_style == "compact":
        return "2024/1/5"
    if fmt.date_style == "slash":
        return "20240105"
    return "2024/1/7"


def _pv01_details(
    out_date: date,
    out_amount: Decimal,
    in_date: date,
    in_amount: Decimal,
) -> dict[str, Any]:
    larger = max(out_amount, in_amount)
    return {
        "out_date": out_date.isoformat(),
        "out_amount": f"{out_amount:.2f}",
        "in_date": in_date.isoformat(),
        "in_amount": f"{in_amount:.2f}",
        "business_days": business_days_between(out_date, in_date),
        "amount_difference_ratio": f"{abs(out_amount - in_amount) / larger:.6f}",
    }


def _date_text(fmt: BankFormat, txn: Txn) -> str:
    if txn.date_text_override:
        return txn.date_text_override
    if fmt.date_style == "compact":
        return f"{txn.txn_date.year}{txn.txn_date.month:02d}{txn.txn_date.day:02d}"
    if fmt.date_style == "slash":
        return f"{txn.txn_date.year}/{txn.txn_date.month}/{txn.txn_date.day}"
    return f"{txn.txn_date.year}年{txn.txn_date.month}月{txn.txn_date.day}日"


def _signed_amount_text(row: BankRow) -> str:
    txn = row.txn
    if txn.amount_text_override:
        return txn.amount_text_override
    sign = "+" if txn.direction == "in" else "-"
    return f"{sign}{txn.amount:,.2f}"


def _unsigned_amount_text(row: BankRow) -> str:
    if row.txn.amount_text_override:
        return row.txn.amount_text_override
    return f"{row.txn.amount:,.2f}"


def _serialize_bank(
    fmt: BankFormat,
    rows: Sequence[BankRow],
    meta: dict[str, Any],
) -> tuple[bytes, dict[str, Any]]:
    edge = _collect_bank_edge_cases(fmt, rows)
    if fmt.kind == "csv":
        output = io.StringIO(newline="")
        writer = csv.writer(output, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        writer.writerow([f"# {SYNTHETIC_MARKER} - 银行流水（B 格式，单列带符号）"])
        writer.writerow(
            [f"# 账户名称：{ISSUER}；账号：{ISSUER_ACCOUNT_B}；币种：CNY；数据性质：{SYNTHETIC_MARKER}"]
        )
        writer.writerow(["交易日期", "交易金额", "余额", "对方户名", "对方账号", "摘要"])
        for row in rows:
            writer.writerow(
                [
                    _date_text(fmt, row.txn),
                    _signed_amount_text(row),
                    f"{row.balance:,.2f}",
                    row.txn.counterparty,
                    row.txn.account,
                    row.txn.summary,
                ]
            )
        return output.getvalue().encode("utf-8"), edge

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "流水"
    if fmt.amount_style == "debit_credit":
        worksheet.append([f"{SYNTHETIC_MARKER} - 银行流水（A 格式，借贷分列）"])
        worksheet.append(
            [
                f"账户名称：{ISSUER}",
                f"账号：{ISSUER_ACCOUNT}",
                "币种：CNY",
                f"数据性质：{SYNTHETIC_MARKER}",
            ]
        )
        worksheet.append(["期间：2024-01-01 至 2024-12-31"])
        worksheet.append(
            ["交易日期", "交易时间", "借方金额", "贷方金额", "账户余额", "对方户名", "对方账号", "摘要"]
        )
        for row in rows:
            debit = _unsigned_amount_text(row) if row.txn.direction == "out" else ""
            credit = _unsigned_amount_text(row) if row.txn.direction == "in" else ""
            worksheet.append(
                [
                    _date_text(fmt, row.txn),
                    "09:30:00",
                    debit,
                    credit,
                    f"{row.balance:,.2f}",
                    row.txn.counterparty,
                    row.txn.account,
                    row.txn.summary,
                ]
            )
    else:
        worksheet.append([f"{SYNTHETIC_MARKER} - 银行流水（C 格式，收入/支出分列）"])
        worksheet.append(
            [f"账户名称：{ISSUER}；账号：{ISSUER_ACCOUNT_C}；币种：CNY；数据性质：{SYNTHETIC_MARKER}"]
        )
        worksheet.append(
            ["交易日期", "发生额", "借贷方向", "余额", "对方账户名称", "对方账号", "用途", "数据来源"]
        )
        for row in rows:
            worksheet.append(
                [
                    _date_text(fmt, row.txn),
                    _unsigned_amount_text(row),
                    "收入" if row.txn.direction == "in" else "支出",
                    f"{row.balance:,.2f}",
                    row.txn.counterparty,
                    row.txn.account,
                    row.txn.summary,
                    SYNTHETIC_MARKER,
                ]
            )

    for cell in worksheet[1]:
        cell.font = Font(bold=True)
    worksheet.column_dimensions["A"].width = 22
    worksheet.column_dimensions["B"].width = 18
    worksheet.column_dimensions["C"].width = 18
    worksheet.column_dimensions["D"].width = 18
    worksheet.column_dimensions["E"].width = 40
    worksheet.column_dimensions["F"].width = 24
    worksheet.freeze_panes = "A2"

    properties = workbook.properties
    properties.creator = "Cyron Nexus Synthetic Generator"
    properties.lastModifiedBy = "Cyron Nexus Synthetic Generator"
    properties.created = FIXED_TIMESTAMP
    properties.modified = FIXED_TIMESTAMP
    properties.title = f"{SYNTHETIC_MARKER} - {fmt.filename}"
    properties.subject = f"{SYNTHETIC_MARKER} 银行流水"
    properties.description = f"{SYNTHETIC_MARKER}：本文件为虚构数据，不含真实公司或个人信息。"
    properties.keywords = SYNTHETIC_MARKER
    properties.category = "synthetic"
    properties.revision = "1"

    buffer = io.BytesIO()
    workbook.save(buffer)
    return _normalise_ooxml(buffer.getvalue()), edge


def _collect_bank_edge_cases(fmt: BankFormat, rows: Sequence[BankRow]) -> dict[str, Any]:
    dates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    full_width: list[dict[str, Any]] = []
    thousands: list[dict[str, Any]] = []
    negative_sign: list[dict[str, Any]] = []
    long_name: dict[str, Any] | None = None
    rare_name: dict[str, Any] | None = None
    for row in rows:
        date_text = _date_text(fmt, row.txn)
        style = _date_style_of(date_text)
        dates[style].append({"row": row.source_row, "value": date_text})
        amount_texts = (
            [_signed_amount_text(row)] if fmt.amount_style == "signed" else [_unsigned_amount_text(row)]
        )
        for text in amount_texts:
            if FULL_WIDTH_RE.search(text):
                full_width.append({"row": row.source_row, "value": text})
            if THOUSANDS_RE.search(text):
                thousands.append({"row": row.source_row, "value": text})
            if text.startswith("-"):
                negative_sign.append({"row": row.source_row, "value": text})
        if len(row.txn.counterparty) > 200 and long_name is None:
            long_name = {
                "row": row.source_row,
                "length": len(row.txn.counterparty),
                "value": row.txn.counterparty,
            }
        if "龘" in row.txn.counterparty and rare_name is None:
            rare_name = {"row": row.source_row, "value": row.txn.counterparty}
    return {
        "date_formats": {style: examples[:3] for style, examples in sorted(dates.items())},
        "full_width_examples": full_width[:3],
        "thousand_separator_examples": thousands[:3],
        "negative_sign_examples": negative_sign[:3],
        "long_counterparty": long_name,
        "rare_character": rare_name,
    }


def _date_style_of(text: str) -> str:
    if "年" in text:
        return "chinese"
    if "/" in text:
        return "slash"
    return "compact"


# --------------------------------------------------------------------------- contracts and visits


@dataclass(frozen=True)
class Contract:
    contract_id: str
    counterparty: str
    subject: str
    unit_price: Decimal
    credit_days: int
    settlement: str
    signed_on: date
    signatory: str
    filename: str
    kind: Literal["pdf", "docx"]
    baseline: bool
    positive: bool | None


def _build_contracts(
    patterns_per_type: int,
) -> tuple[dict[str, bytes], list[PatternSample], dict[str, dict[str, Any]]]:
    contracts: list[Contract] = []
    for index, price in enumerate(CONTRACT_BASELINE_PRICES, start=1):
        contracts.append(
            Contract(
                contract_id=f"HT-BASE-{index:02d}",
                counterparty=f"合成基线供应商{index:02d}有限公司",
                subject=CONTRACT_SUBJECT,
                unit_price=price,
                credit_days=CONTRACT_CREDIT_DAYS,
                settlement=CONTRACT_SETTLEMENT,
                signed_on=date(2024, 2, 1) + timedelta(days=index),
                signatory=f"合成签约人B{index:02d}",
                filename=f"synthetic_contract_baseline_{index:02d}.docx",
                kind="docx",
                baseline=True,
                positive=None,
            )
        )
    for index in range(patterns_per_type):
        label = index + 1
        contracts.append(
            Contract(
                contract_id=f"HT-PV06P-{label:02d}",
                counterparty=f"合成高价供应商P06P-{label:02d}有限公司",
                subject=CONTRACT_SUBJECT,
                unit_price=CONTRACT_OUTLIER_PRICE,
                credit_days=CONTRACT_CREDIT_DAYS,
                settlement=CONTRACT_SETTLEMENT,
                signed_on=date(2024, 3, 1) + timedelta(days=index),
                signatory=f"合成签约人P{label:02d}",
                filename=f"synthetic_contract_pv06_pos_{label:02d}.{('pdf' if index % 2 == 0 else 'docx')}",
                kind="pdf" if index % 2 == 0 else "docx",
                baseline=False,
                positive=True,
            )
        )
        contracts.append(
            Contract(
                contract_id=f"HT-PV06N-{label:02d}",
                counterparty=f"合成平价供应商P06N-{label:02d}有限公司",
                subject=CONTRACT_SUBJECT,
                unit_price=CONTRACT_NORMAL_SAMPLE_PRICE,
                credit_days=CONTRACT_CREDIT_DAYS,
                settlement=CONTRACT_SETTLEMENT,
                signed_on=date(2024, 4, 1) + timedelta(days=index),
                signatory=f"合成签约人N{label:02d}",
                filename=f"synthetic_contract_pv06_neg_{label:02d}.{('pdf' if index % 2 == 1 else 'docx')}",
                kind="pdf" if index % 2 == 1 else "docx",
                baseline=False,
                positive=False,
            )
        )

    median = _median_decimal([contract.unit_price for contract in contracts])
    payloads: dict[str, bytes] = {}
    meta: dict[str, dict[str, Any]] = {}
    samples: list[PatternSample] = []
    for contract in contracts:
        payloads[contract.filename] = _render_contract(contract)
        deviation = abs(contract.unit_price - median) / median
        details = {
            "contract_id": contract.contract_id,
            "subject": contract.subject,
            "unit_price": f"{contract.unit_price:.2f}",
            "currency": "CNY",
            "unit_text": "元/件",
            "credit_days": contract.credit_days,
            "settlement": contract.settlement,
            "median_unit_price": f"{median:.2f}",
            "deviation_ratio": f"{deviation:.6f}",
        }
        meta[contract.filename] = {
            "contract": details,
            "note": (
                "PV-06 基线合同（用于计算同类中位数）"
                if contract.baseline
                else (
                    "单价高于同类中位数 30% 以上。" if contract.positive else "单价接近同类中位数（负样本）。"
                )
            ),
        }
        if not contract.baseline:
            samples.append(
                PatternSample(
                    pattern="PV-06",
                    file=contract.filename,
                    positive=bool(contract.positive),
                    note=meta[contract.filename]["note"],
                    details=details,
                )
            )
    return payloads, samples, meta


def _render_contract(contract: Contract) -> bytes:
    lines = [
        f"{SYNTHETIC_MARKER}声明：本文件为虚构数据，仅用于系统演示与评测，不含任何真实公司或个人信息。",
        f"合同编号：{contract.contract_id}",
        f"甲方（买方）：{ISSUER}",
        f"乙方（卖方）：{contract.counterparty}",
        f"合同标的：{contract.subject}",
        f"单价：{contract.unit_price:.2f} 元/件",
        f"信用期：{contract.credit_days} 天",
        f"结算方式：{contract.settlement}",
        "交付方式：送货至甲方指定仓库",
        f"签署日期：{contract.signed_on.isoformat()}",
        f"签署人：{contract.signatory}",
    ]
    if contract.kind == "pdf":
        return _render_pdf(f"{SYNTHETIC_MARKER} - 采购合同", lines, subject=f"{SYNTHETIC_MARKER} 合同")
    return _render_docx(
        f"{SYNTHETIC_MARKER} - 采购合同",
        lines,
        title=f"{SYNTHETIC_MARKER} 合同 {contract.contract_id}",
    )


def _build_visits(
    patterns_per_type: int,
) -> tuple[dict[str, bytes], list[PatternSample], dict[str, dict[str, Any]]]:
    payloads: dict[str, bytes] = {}
    meta: dict[str, dict[str, Any]] = {}
    samples: list[PatternSample] = []
    for index in range(patterns_per_type):
        label = index + 1
        for positive, address, org_name, prefix in (
            (True, RELATED_ADDRESS, RELATED_ADDRESS_OWNER, "pos"),
            (False, UNRELATED_ADDRESS, f"合成走访单位N-{label:02d}有限公司", "neg"),
        ):
            filename = f"synthetic_visit_pv07_{prefix}_{label:02d}.docx"
            interviewee = f"合成受访人P07{prefix.upper()}-{label:02d}"
            details = {
                "address": address,
                "related_entity": RELATED_ADDRESS_OWNER if positive else None,
                "registered_address": RELATED_ADDRESS if positive else None,
                "interviewee_name": interviewee,
                "org_name": org_name,
                "visited_on": (date(2024, 9, 10) + timedelta(days=index)).isoformat(),
            }
            lines = [
                f"{SYNTHETIC_MARKER}声明：本文件为虚构数据，仅用于系统演示与评测，不含任何真实公司或个人信息。",
                f"走访日期：{details['visited_on']}",
                f"走访地点：{address}",
                f"受访人：{interviewee}",
                "职务：财务负责人",
                f"受访单位：{org_name}",
                "关键陈述：本单位与发行人之间的交易真实、定价公允，不存在未披露的关联关系。",
            ]
            payloads[filename] = _render_docx(
                f"{SYNTHETIC_MARKER} - 走访记录",
                lines,
                title=f"{SYNTHETIC_MARKER} 走访记录 {label:02d}",
            )
            meta[filename] = {
                "visit": details,
                "note": (
                    f"走访地址等于 {RELATED_ADDRESS_OWNER} 的注册地址。"
                    if positive
                    else "走访地址与关联方注册地址不重合（负样本）。"
                ),
            }
            samples.append(
                PatternSample(
                    pattern="PV-07",
                    file=filename,
                    positive=positive,
                    note=meta[filename]["note"],
                    details=details,
                )
            )
    return payloads, samples, meta


def _build_confirmation() -> tuple[dict[str, bytes], dict[str, Any]]:
    filename = "synthetic_confirmation_balance_01.pdf"
    lines = [
        f"{SYNTHETIC_MARKER}声明：本文件为虚构数据，仅用于系统演示与评测，不含任何真实公司或个人信息。",
        "函证编号：HZ-2024-001",
        f"函证对象：{CUSTOMERS[0]}",
        "函证类型：余额",
        f"截止日期：{PERIOD_END.isoformat()}",
        "函证金额：1,234,567.89 元",
        "回函结论：相符（positive）",
        f"发函人：{ISSUER}",
    ]
    payload = _render_pdf(f"{SYNTHETIC_MARKER} - 银行询证函", lines, subject=f"{SYNTHETIC_MARKER} 函证")
    meta = {
        "confirmation": {
            "confirmee_name": CUSTOMERS[0],
            "confirmation_type": "balance",
            "amount": "1234567.89",
            "currency": "CNY",
            "as_of": PERIOD_END.isoformat(),
            "reply_status": "positive",
        },
        "note": "用于演示的余额函证。",
    }
    return {filename: payload}, {filename: meta}


# --------------------------------------------------------------------------- PDF and DOCX helpers


def _normalise_ooxml(payload: bytes) -> bytes:
    """Rewrite an OOXML zip with fixed entry timestamps and a fixed core ``modified`` value.

    openpyxl and python-docx stamp the current time into the zip local headers and into
    ``docProps/core.xml`` even when ``core_properties.modified`` is set. Rewriting the archive is
    what makes repeated generator runs byte-identical.
    """
    source = zipfile.ZipFile(io.BytesIO(payload))
    output = io.BytesIO()
    try:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as target:
            for info in source.infolist():
                data = source.read(info.filename)
                if info.filename == "docProps/core.xml":
                    data = CORE_MODIFIED_RE.sub(rb"\g<1>2024-01-01T00:00:00Z\g<2>", data)
                normalised = zipfile.ZipInfo(info.filename, date_time=(1980, 1, 1, 0, 0, 0))
                normalised.compress_type = zipfile.ZIP_DEFLATED
                normalised.external_attr = info.external_attr
                target.writestr(normalised, data)
    finally:
        source.close()
    return output.getvalue()


def _render_pdf(title: str, lines: Sequence[str], *, subject: str) -> bytes:
    document = pymupdf.open()
    try:
        page = document.new_page()
        page.insert_text((72, 72), title, fontsize=16, fontname="china-s")
        y = 104
        for line in lines:
            page.insert_text((72, y), line, fontsize=10.5, fontname="china-s")
            y += 19
        document.set_metadata(
            {
                "title": title,
                "author": "Cyron Nexus Synthetic Generator",
                "subject": subject,
                "keywords": SYNTHETIC_MARKER,
                "creator": GENERATOR_NAME,
                "producer": "Cyron Nexus Synthetic Generator",
                "creationDate": "D:20240101000000Z",
                "modDate": "D:20240101000000Z",
            }
        )
        payload = document.tobytes()
    finally:
        document.close()
    # MuPDF writes a random trailer /ID. Replace it with a fixed value so repeated runs are
    # byte-identical; the replacement keeps the same length, so xref offsets stay valid.
    fixed = b"/ID[<" + b"0" * 32 + b"><" + b"0" * 32 + b">]"
    return PDF_ID_RE.sub(fixed, payload)


def _render_docx(heading_text: str, lines: Sequence[str], *, title: str) -> bytes:
    document = Document()
    heading = document.add_heading(heading_text, level=0)
    heading.runs[0].font.size = Pt(16)
    for line in lines:
        document.add_paragraph(line)
    core = document.core_properties
    core.author = "Cyron Nexus Synthetic Generator"
    core.last_modified_by = "Cyron Nexus Synthetic Generator"
    core.created = FIXED_TIMESTAMP
    core.modified = FIXED_TIMESTAMP
    core.title = title
    core.subject = f"{SYNTHETIC_MARKER} 私有资料"
    core.comments = f"{SYNTHETIC_MARKER}：本文件为虚构数据，不含真实公司或个人信息。"
    core.keywords = SYNTHETIC_MARKER
    core.category = "synthetic"
    core.revision = 1
    buffer = io.BytesIO()
    document.save(buffer)
    return _normalise_ooxml(buffer.getvalue())


# --------------------------------------------------------------------------- manifest


def _manifest_payload(
    *,
    seed: int,
    patterns_per_type: int,
    payloads: dict[str, bytes],
    samples: Sequence[PatternSample],
    file_meta: dict[str, dict[str, Any]],
    known_counterparties: Collection[str],
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    samples_sorted = sorted(
        samples,
        key=lambda sample: (sample.pattern, sample.file, sample.positive, sample.txn_ids, sample.note),
    )
    files: list[ManifestFile] = []
    for name in sorted(payloads):
        planted = tuple(sorted({sample.pattern for sample in samples_sorted if sample.file == name}))
        positive = any(sample.positive for sample in samples_sorted if sample.file == name)
        meta = file_meta.get(name, {})
        note = str(meta.get("note", ""))
        files.append(
            ManifestFile(
                path=name,
                sha256=hashlib.sha256(payloads[name]).hexdigest(),
                doc_type=_doc_type_of(name),
                planted=planted,
                positive=positive,
                note=note,
                extra={key: value for key, value in meta.items() if key != "note"},
            )
        )

    pattern_entries: list[dict[str, Any]] = []
    counts: dict[str, dict[str, Any]] = {}
    for sample in samples_sorted:
        meta = file_meta.get(sample.file, {})
        rows = [meta.get("row_by_txn", {}).get(txn_id) for txn_id in sample.txn_ids]
        pattern_entries.append(
            {
                "pattern": sample.pattern,
                "rule_id": sample.pattern,
                "file": sample.file,
                "positive": sample.positive,
                "txn_ids": list(sample.txn_ids),
                "rows": [row for row in rows if row is not None],
                "note": sample.note,
                "details": sample.details,
            }
        )
        bucket = counts.setdefault(
            sample.pattern,
            {"positive": 0, "negative": 0, "per_file": defaultdict(lambda: {"positive": 0, "negative": 0})},
        )
        key = "positive" if sample.positive else "negative"
        bucket[key] += 1
        bucket["per_file"][sample.file][key] += 1

    pattern_counts: dict[str, Any] = {}
    for pattern in sorted(counts):
        bucket = counts[pattern]
        pattern_counts[pattern] = {
            "positive": bucket["positive"],
            "negative": bucket["negative"],
            "per_file": {name: dict(values) for name, values in sorted(bucket["per_file"].items())},
        }

    edge_cases: dict[str, Any] = {
        "date_formats": {},
        "full_width_examples": [],
        "thousand_separator_examples": [],
        "negative_sign_examples": [],
        "long_counterparty": None,
        "rare_character": None,
    }
    for file in files:
        extra = file.extra
        for style, examples in extra.get("date_formats", {}).items():
            edge_cases["date_formats"].setdefault(style, []).extend(
                {"file": file.path, **example} for example in examples
            )
        for key in (
            "full_width_examples",
            "thousand_separator_examples",
            "negative_sign_examples",
        ):
            edge_cases[key].extend({"file": file.path, **example} for example in extra.get(key, []))
        if edge_cases["long_counterparty"] is None and extra.get("long_counterparty"):
            edge_cases["long_counterparty"] = {"file": file.path, **extra["long_counterparty"]}
        if edge_cases["rare_character"] is None and extra.get("rare_character"):
            edge_cases["rare_character"] = {"file": file.path, **extra["rare_character"]}

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generator": GENERATOR_NAME,
        "seed": seed,
        "patterns_per_type": patterns_per_type,
        "synthetic": True,
        "marker": SYNTHETIC_MARKER,
        "disclaimer": (
            f"{SYNTHETIC_MARKER}：本目录中的所有文件均为程序生成的虚构资料，"
            "仅用于系统演示与评测，不包含任何真实公司、个人、身份证号或手机号。"
        ),
        "issuer": {
            "name": ISSUER,
            "accounts": {
                "a": ISSUER_ACCOUNT,
                "b": ISSUER_ACCOUNT_B,
                "c": ISSUER_ACCOUNT_C,
            },
        },
        "accounting_period_end": PERIOD_END.isoformat(),
        "related_parties": list(RELATED_PARTIES),
        "related_party_addresses": {RELATED_ADDRESS_OWNER: RELATED_ADDRESS},
        "customers": list(CUSTOMERS),
        "suppliers": list(SUPPLIERS),
        "known_counterparties": sorted(known_counterparties),
        "pattern_counts": pattern_counts,
        "patterns": pattern_entries,
        "files": [
            {
                "path": file.path,
                "sha256": file.sha256,
                "doc_type": file.doc_type,
                "planted": list(file.planted),
                "positive": file.positive,
                "note": file.note,
                **file.extra,
            }
            for file in files
        ],
        "edge_cases": edge_cases,
        "manifest_file": {
            "path": MANIFEST_FILENAME,
            "note": "manifest 不记录自身 sha256；其余每个文件的 sha256 均在 files[] 中。",
        },
    }
    return payload, tuple(payload["files"])


def _doc_type_of(filename: str) -> str:
    if "bank_" in filename:
        return "bank_statement"
    if "contract_" in filename:
        return "contract"
    if "visit_" in filename:
        return "visit_record"
    if "confirmation_" in filename:
        return "confirmation"
    return "other"


# --------------------------------------------------------------------------- public API


def generate(
    out_dir: Path | str,
    seed: int = 42,
    patterns_per_type: int = 2,
) -> SyntheticManifest:
    """Generate the corpus into ``out_dir`` and return the manifest.

    Existing files in ``out_dir`` that start with ``synthetic_`` are replaced; every other file is
    left untouched. The same ``(seed, patterns_per_type)`` always produces identical bytes.
    """
    if patterns_per_type < 1:
        raise ValueError("patterns_per_type must be >= 1")
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)

    known_counterparties = _known_counterparties(patterns_per_type)
    payloads: dict[str, bytes] = {}
    samples: list[PatternSample] = []
    file_meta: dict[str, dict[str, Any]] = {}

    for fmt in BANK_FORMATS:
        rows, bank_samples, meta = _build_bank(fmt, patterns_per_type, known_counterparties)
        payload, edge = _serialize_bank(fmt, rows, meta)
        payloads[fmt.filename] = payload
        samples.extend(bank_samples)
        file_meta[fmt.filename] = {**meta, **edge}

    contract_payloads, contract_samples, contract_meta = _build_contracts(patterns_per_type)
    payloads.update(contract_payloads)
    samples.extend(contract_samples)
    file_meta.update(contract_meta)

    visit_payloads, visit_samples, visit_meta = _build_visits(patterns_per_type)
    payloads.update(visit_payloads)
    samples.extend(visit_samples)
    file_meta.update(visit_meta)

    confirmation_payloads, confirmation_meta = _build_confirmation()
    payloads.update(confirmation_payloads)
    file_meta.update(confirmation_meta)

    manifest_payload, files = _manifest_payload(
        seed=seed,
        patterns_per_type=patterns_per_type,
        payloads=payloads,
        samples=samples,
        file_meta=file_meta,
        known_counterparties=known_counterparties,
    )
    manifest_bytes = (
        json.dumps(manifest_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")

    _cleanup(output)
    for name in sorted(payloads):
        (output / name).write_bytes(payloads[name])
    (output / MANIFEST_FILENAME).write_bytes(manifest_bytes)

    return SyntheticManifest(
        seed=seed,
        patterns_per_type=patterns_per_type,
        out_dir=output,
        files=files,
        patterns=tuple(samples),
        payload=manifest_payload,
    )


def _cleanup(output: Path) -> None:
    for child in output.iterdir():
        if child.is_file() and child.name.startswith("synthetic_"):
            child.unlink()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(f"{SYNTHETIC_MARKER}生成器：银行流水、合同、走访记录、函证（全部为虚构数据）。")
    )
    parser.add_argument("--out", required=True, type=Path, help="输出目录（已存在时只替换 synthetic_* 文件）")
    parser.add_argument("--seed", type=int, default=42, help="伪随机种子（默认 42）")
    parser.add_argument(
        "--patterns-per-type",
        type=int,
        default=2,
        help="每份流水中每种模式的正/负样本数（默认 2，E9 数据集用 20）",
    )
    args = parser.parse_args(argv)
    manifest = generate(args.out, seed=args.seed, patterns_per_type=args.patterns_per_type)
    print(f"{SYNTHETIC_MARKER}: wrote {len(manifest.files)} files to {manifest.out_dir}")
    print(f"manifest: {manifest.manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
