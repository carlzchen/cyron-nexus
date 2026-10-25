"""金额/比例规范化（AC6、edge case「不足1%」）。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from nexus_extract_worker.service.normalize import (
    decimal_str,
    normalize_amount,
    normalize_ratio,
    normalize_text,
    ratio_payload,
)


def test_amount_in_ten_thousands_is_converted_to_yuan() -> None:
    """AC6：'1,234.56' + '万元' → Decimal('12345600')。"""
    amount = normalize_amount("1,234.56", "万元")

    assert amount == Decimal("12345600")
    assert isinstance(amount, Decimal)
    assert str(amount) == "12345600"


@pytest.mark.parametrize(
    ("text", "unit_text", "expected"),
    [
        ("1,234.56", "万元", Decimal("12345600")),
        ("1234.56", "万港元", Decimal("12345600")),
        ("3.5", "亿元", Decimal("350000000")),
        ("120", "千元", Decimal("120000")),
        ("980.00", "元", Decimal("980")),
        ("￥1,000", "", Decimal("1000")),
    ],
)
def test_amount_units_are_normalized_to_the_base_unit(text: str, unit_text: str, expected: Decimal) -> None:
    assert normalize_amount(text, unit_text) == expected


def test_amount_without_commas_and_with_fullwidth_digits() -> None:
    assert normalize_amount("１２３４．５６", "万元") == Decimal("12345600")


def test_amount_with_unknown_unit_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown amount unit"):
        normalize_amount("10", "手")


def test_amount_without_number_is_rejected() -> None:
    with pytest.raises(ValueError, match="no amount"):
        normalize_amount("—", "万元")


def test_ratio_percentage_becomes_fraction() -> None:
    assert normalize_ratio("12.35%") == Decimal("0.1235")
    assert normalize_ratio("35.00％") == Decimal("0.35")
    assert normalize_ratio("100%") == Decimal("1")


@pytest.mark.parametrize("text", ["不足1%", "不超过5%", "5%以上", "约3%", "—", "", None])
def test_qualitative_or_missing_ratio_returns_none(text: str | None) -> None:
    """edge case：比例"不足1%" → None（原文由 ratio_payload 保留）。"""
    assert normalize_ratio(text) is None


def test_ratio_payload_keeps_raw_text_when_value_is_unknown() -> None:
    payload = ratio_payload("不足1%")

    assert payload == {"raw_text": "不足1%"}
    assert "value" not in payload


def test_ratio_payload_keeps_raw_text_with_value() -> None:
    assert ratio_payload("12.35%") == {"value": "0.1235", "raw_text": "12.35%"}


def test_out_of_range_ratio_returns_none() -> None:
    assert normalize_ratio("150%") is None


def test_normalize_text_folds_width_quotes_and_whitespace() -> None:
    assert normalize_text(" 山东（天岳） \n“先进”\t") == '山东(天岳)"先进"'


def test_decimal_str_has_no_trailing_zeros_or_exponent() -> None:
    assert decimal_str(Decimal("0.12350")) == "0.1235"
    assert decimal_str(Decimal("12345600.00")) == "12345600"
    assert decimal_str(Decimal("0")) == "0"
