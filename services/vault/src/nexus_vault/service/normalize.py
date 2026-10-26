"""Bank statement standardisation: column mapping -> one :class:`TxnDraft` per transaction row.

The rules come from spec 7 (edge cases 18/19) and data-model.md#bank_transactions:

* dates arrive in several shapes (``2024/1/5``, ``20240105``, ``2024年1月5日``, Excel serial numbers);
* amounts carry thousands separators, currency symbols, full-width characters and a sign for direction;
* the amount stored is always positive, direction lives in ``direction`` (``in`` / ``out``);
* balance continuity is checked per bank account and discontinuous rows are **kept** with
  ``balance_ok=False`` -- never dropped.

All money is :class:`decimal.Decimal` (JSON/DB are strings); floats are only accepted as *input* from
the spreadsheet reader and are converted through ``str`` so no binary rounding survives.
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from nexus_common.errors import NexusError
from nexus_vault.service.mappings import find_header_row, header_text

DEFAULT_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y%m%d",
    "%Y年%m月%d日",
    "%Y.%m.%d",
)

#: Rows that are totals, page footers or repeated headings (edge case: 空行/合计行/页脚 -> skipped).
_SKIP_ROW_RE = re.compile(
    r"^(合计|小计|总计|本页合计|本期合计|累计|承前页|接下页|打印日期|打印时间|账户名称|开户行|账号[:：]?|"
    r"第\s*\d+\s*页|共\s*\d+\s*页)"
)
_SKIP_TEXT_RE = re.compile(r"第\s*\d+\s*页|共\s*\d+\s*页|打印日期|打印时间")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_COMPACT_DATE_RE = re.compile(r"^\d{8}$")
_ACCOUNT_DIGITS_RE = re.compile(r"^\d{8,}$")
_CURRENCY_CHARS = "￥¥$€£元人民币"

_IN_VALUES = frozenset(
    {"收", "收入", "入", "转入", "进", "进账", "存入", "贷", "贷方", "in", "credit", "+", "收款"}
)
_OUT_VALUES = frozenset(
    {"支", "支出", "出", "转出", "出账", "取出", "借", "借方", "out", "debit", "-", "付款"}
)

_RAW_MASK_KEYS = ("counterparty_account", "account_no", "对方账号", "账号")


class MappingError(NexusError):
    """INVALID_BANK_MAPPING with the offending rows/properties in ``extra``."""

    def __init__(self, detail: str, *, errors: list[str] | None = None) -> None:
        super().__init__("INVALID_BANK_MAPPING", detail, errors=errors or [])
        self.errors: list[str] = list(errors or [])


@dataclass(slots=True)
class TxnDraft:
    """One normalised transaction row, before it becomes a ``bank_transactions`` row."""

    source_row: int
    txn_at: datetime.datetime
    amount: Decimal
    direction: str
    balance: Decimal | None = None
    currency: str = "CNY"
    counterparty_name: str | None = None
    counterparty_account: str | None = None
    summary: str | None = None
    balance_ok: bool = True
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MappingSpec:
    """Validated view of one ``BankColumnMapping`` JSON object."""

    header_row: int
    txn_at: str
    amount: str | None
    debit: str | None
    credit: str | None
    direction: str | None
    balance: str | None
    counterparty_name: str
    counterparty_account: str | None
    summary: str | None
    currency: str | None
    date_formats: tuple[str, ...]
    amount_sign: str


def build_mapping(mapping: dict[str, Any]) -> MappingSpec:
    """Validate a mapping object; incomplete or contradictory -> ``INVALID_BANK_MAPPING``."""
    if not isinstance(mapping, dict):
        raise MappingError("mapping must be an object")
    columns = mapping.get("columns")
    if not isinstance(columns, dict):
        raise MappingError("mapping.columns is required")

    def name(key: str) -> str | None:
        value = columns.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    txn_at = name("txn_at")
    if txn_at is None:
        raise MappingError("mapping.columns.txn_at is required")
    amount = name("amount")
    raw_debit_credit = mapping.get("debit_credit")
    debit_credit: dict[str, Any] = raw_debit_credit if isinstance(raw_debit_credit, dict) else {}
    debit = _optional_text(debit_credit.get("debit"))
    credit = _optional_text(debit_credit.get("credit"))
    if amount is None and not (debit and credit):
        raise MappingError("mapping needs columns.amount or debit_credit.debit + debit_credit.credit")
    counterparty_name = name("counterparty_name")
    if counterparty_name is None:
        raise MappingError("mapping.columns.counterparty_name is required")

    formats = mapping.get("date_formats")
    date_formats = (
        tuple(str(item) for item in formats)
        if isinstance(formats, list) and formats
        else DEFAULT_DATE_FORMATS
    )
    amount_sign = mapping.get("amount_sign") or "as_is"
    if amount_sign not in ("as_is", "invert"):
        raise MappingError(f"mapping.amount_sign must be as_is or invert, got {amount_sign!r}")
    header_row = int(mapping.get("header_row") or 1)
    if header_row < 1:
        raise MappingError("mapping.header_row must be >= 1")
    return MappingSpec(
        header_row=header_row,
        txn_at=txn_at,
        amount=amount,
        debit=debit,
        credit=credit,
        direction=name("direction_expr") or name("direction"),
        balance=name("balance"),
        counterparty_name=counterparty_name,
        counterparty_account=name("counterparty_account"),
        summary=name("summary"),
        currency=name("currency"),
        date_formats=date_formats,
        amount_sign=amount_sign,
    )


def _optional_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


# --- scalar normalisation ------------------------------------------------------------------------


def parse_decimal(value: Any) -> Decimal | None:
    """``'1,234.56'`` / ``'（1,234.56）'`` / ``'-1234.56元'`` / ``'￥1,234.56'`` -> Decimal."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return Decimal(str(value))
    text = unicodedata.normalize("NFKC", str(value)).strip()
    if not text:
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1]
    for symbol in ("−", "–", "—", "－"):
        text = text.replace(symbol, "-")
    for symbol in _CURRENCY_CHARS:
        text = text.replace(symbol, "")
    text = text.replace(",", "").replace(" ", "").replace("\u00a0", "")
    if text.endswith(("负", "支出")):
        negative = True
        text = text[:-1]
    if text.startswith("+"):
        text = text[1:]
    if text in ("", "-", "--"):
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return -number if negative else number


def parse_datetime(value: Any, formats: tuple[str, ...] = DEFAULT_DATE_FORMATS) -> datetime.datetime | None:
    """Parse one statement date/time cell into a timezone-aware UTC datetime.

    Bank exports do not carry a timezone, so a value without one is taken as UTC (all rule windows are
    day based); dates without a time component become midnight UTC.
    """
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=datetime.UTC) if value.tzinfo is None else value.astimezone(datetime.UTC)
    if isinstance(value, datetime.date):
        return datetime.datetime(value.year, value.month, value.day, tzinfo=datetime.UTC)
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return _parse_numeric_date(value)
    text = unicodedata.normalize("NFKC", str(value)).strip()
    if not text:
        return None
    date_part, time_part = text, None
    if " " in text or "T" in text:
        head, _, tail = text.replace("T", " ").partition(" ")
        if _TIME_RE.match(tail.strip()):
            date_part, time_part = head.strip(), tail.strip()
    parsed = _parse_date_text(date_part, formats)
    if parsed is None:
        return None
    if time_part is not None:
        match = _TIME_RE.match(time_part)
        if match is not None:  # pragma: no branch - the regex already matched above
            hour, minute, second = int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)
            if hour > 23 or minute > 59 or second > 59:
                return None
            parsed = parsed.replace(hour=hour, minute=minute, second=second)
    return parsed.replace(tzinfo=datetime.UTC)


def _parse_date_text(text: str, formats: tuple[str, ...]) -> datetime.datetime | None:
    if _COMPACT_DATE_RE.match(text):
        try:
            return datetime.datetime.strptime(text, "%Y%m%d")
        except ValueError:
            return None
    for fmt in formats:
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


def _parse_numeric_date(value: int | float) -> datetime.datetime | None:
    """8-digit compact dates and Excel serial numbers (1900 date system)."""
    number = int(value) if float(value).is_integer() else 0
    if _COMPACT_DATE_RE.match(str(number)) and 19000101 <= number <= 21001231:
        parsed = _parse_date_text(str(number), DEFAULT_DATE_FORMATS)
        if parsed is not None:
            return parsed.replace(tzinfo=datetime.UTC)
    try:
        serial = float(value)
    except (TypeError, ValueError):
        return None
    # Excel serial 1 = 1900-01-01 in the (buggy) 1900 system; 1899-12-30 is the exact epoch offset.
    moment = datetime.datetime(1899, 12, 30, tzinfo=datetime.UTC) + datetime.timedelta(days=serial)
    if not 1900 <= moment.year <= 2200:
        return None
    return moment


def normalize_direction(value: Any) -> str | None:
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value)).strip().lower()
    if not text:
        return None
    if text in _IN_VALUES:
        return "in"
    if text in _OUT_VALUES:
        return "out"
    return None


def _signed_amount(draft: TxnDraft) -> Decimal:
    return draft.amount if draft.direction == "in" else -draft.amount


# --- standardisation -----------------------------------------------------------------------------


def _cell(row: list[Any], index: int | None) -> Any:
    if index is None or index >= len(row):
        return None
    return row[index]


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return unicodedata.normalize("NFKC", str(value)).strip()


def _is_blank_row(row: list[Any]) -> bool:
    return not any(_text(cell) for cell in row)


def _is_skippable(row: list[Any], header_names: set[str]) -> bool:
    texts = [_text(cell) for cell in row if _text(cell)]
    if not texts:
        return True
    if {header_text(text) for text in texts} <= header_names:
        return True
    if _SKIP_ROW_RE.match(texts[0]):
        return True
    return bool(_SKIP_TEXT_RE.search("".join(texts)))


def _mask(text: str) -> str:
    compact = text.replace(" ", "")
    if _ACCOUNT_DIGITS_RE.match(compact) and len(compact) > 4:
        return "*" * (len(compact) - 4) + compact[-4:]
    return text


def _raw_row(row: list[Any], headers: list[str]) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    for index, header in enumerate(headers):
        if not header:
            continue
        value = _cell(row, index)
        text = _text(value)
        raw[header] = _mask(text) if text else None
    return raw


def _resolve_indexes(spec: MappingSpec, headers: list[str]) -> dict[str, int | None]:
    wanted = {
        "txn_at": spec.txn_at,
        "amount": spec.amount,
        "debit": spec.debit,
        "credit": spec.credit,
        "direction": spec.direction,
        "balance": spec.balance,
        "counterparty_name": spec.counterparty_name,
        "counterparty_account": spec.counterparty_account,
        "summary": spec.summary,
        "currency": spec.currency,
    }
    normalised = [header_text(header) for header in headers]
    indexes: dict[str, int | None] = {}
    missing: list[str] = []
    for key, name in wanted.items():
        if name is None:
            indexes[key] = None
            continue
        try:
            indexes[key] = normalised.index(header_text(name))
        except ValueError:
            if key in ("txn_at", "counterparty_name", "amount", "debit", "credit"):
                missing.append(name)
            indexes[key] = None
    if missing:
        raise MappingError(f"columns not found in the statement header: {', '.join(missing)}")
    return indexes


def standardize(rows: list[list[Any]], mapping: dict[str, Any]) -> list[TxnDraft]:
    """Map + normalise every transaction row; empty/header/total/footer rows are skipped.

    Unparseable rows are collected and reported together (``MappingError.errors``) so the caller can
    fail the whole import instead of writing half a batch.
    """
    spec = build_mapping(mapping)
    header_index = find_header_row(rows, {**mapping, "header_row": spec.header_row})
    if header_index is None:
        raise MappingError("mapping header row not found in the statement")
    headers = [_text(cell) for cell in rows[header_index]]
    indexes = _resolve_indexes(spec, headers)
    header_names = {header_text(header) for header in headers if header_text(header)}

    drafts: list[TxnDraft] = []
    errors: list[str] = []
    for offset, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        if _is_blank_row(row) or _is_skippable(row, header_names):
            continue
        date_cell = _cell(row, indexes["txn_at"])
        txn_at = parse_datetime(date_cell, spec.date_formats)
        if txn_at is None:
            errors.append(f"row {offset}: invalid date {_text(date_cell)!r}")
            continue

        direction: str | None
        if indexes["debit"] is not None or indexes["credit"] is not None:
            debit = parse_decimal(_cell(row, indexes["debit"]))
            credit = parse_decimal(_cell(row, indexes["credit"]))
            if debit is not None and credit is not None:
                errors.append(f"row {offset}: both debit and credit are filled")
                continue
            if debit is None and credit is None:
                continue
            amount = abs(debit) if debit is not None else abs(credit or Decimal(0))
            direction = "out" if debit is not None else "in"
        else:
            raw_amount = parse_decimal(_cell(row, indexes["amount"]))
            if raw_amount is None:
                if _text(_cell(row, indexes["amount"])):
                    errors.append(f"row {offset}: invalid amount {_text(_cell(row, indexes['amount']))!r}")
                continue
            if raw_amount == 0:
                continue
            amount = abs(raw_amount)
            direction = normalize_direction(_cell(row, indexes["direction"]))
            if direction is None:
                direction = "out" if raw_amount < 0 else "in"
            if spec.amount_sign == "invert":
                direction = "in" if direction == "out" else "out"
        if amount == 0:
            continue

        currency_text = _text(_cell(row, indexes["currency"])).upper()
        currency = currency_text if re.fullmatch(r"[A-Z]{3}", currency_text) else "CNY"
        account_text = _text(_cell(row, indexes["counterparty_account"]))
        counterparty_name = _text(_cell(row, indexes["counterparty_name"])) or None
        summary = _text(_cell(row, indexes["summary"])) or None
        drafts.append(
            TxnDraft(
                source_row=offset,
                txn_at=txn_at,
                amount=amount,
                direction=direction,
                balance=parse_decimal(_cell(row, indexes["balance"])),
                currency=currency,
                counterparty_name=counterparty_name,
                counterparty_account=account_text or None,
                summary=summary,
                raw=_raw_row(row, headers),
            )
        )
    if errors:
        raise MappingError(f"{len(errors)} row(s) could not be standardised", errors=errors)
    if not drafts:
        raise MappingError("no transaction rows found in the statement")
    return drafts


def check_balance_continuity(txns: list[TxnDraft]) -> int:
    """Mark rows whose balance does not follow from the previous row; returns the number of breaks.

    ``balance`` may be missing on some rows (some banks only print it on summaries); the expected
    balance therefore carries across rows, adding each transaction's signed amount until a printed
    balance resets the expectation. Broken rows are flagged, never removed.
    """
    breaks = 0
    expected: Decimal | None = None
    for draft in txns:
        if expected is None:
            draft.balance_ok = True
            expected = draft.balance
            continue
        expected = expected + _signed_amount(draft)
        if draft.balance is None:
            draft.balance_ok = True
            continue
        if draft.balance != expected:
            draft.balance_ok = False
            breaks += 1
        else:
            draft.balance_ok = True
        expected = draft.balance
    return breaks


__all__ = [
    "DEFAULT_DATE_FORMATS",
    "MappingError",
    "MappingSpec",
    "TxnDraft",
    "build_mapping",
    "check_balance_continuity",
    "normalize_direction",
    "parse_datetime",
    "parse_decimal",
    "standardize",
]
