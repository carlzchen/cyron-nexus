"""Text/amount/ratio normalization shared by quote verification, merging and resolution.

Decisions (plan.md#t11-extract-core, spec 11.2):
- text: NFKC (full-width → half-width), all whitespace removed, quotes unified;
- amounts and ratios are `Decimal`, never `float` (facts.schema.json#/$defs/money, #/$defs/ratio);
- a qualitative ratio ("不足1%") is not a number: `normalize_ratio` returns None and the caller
  keeps the original text (see `ratio_payload`).
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation

__all__ = [
    "decimal_str",
    "normalize_amount",
    "normalize_ratio",
    "normalize_text",
    "ratio_payload",
    "unit_multiplier",
]

_WHITESPACE_RE = re.compile(r"\s+")
_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
#: 定性/区间表述不能当精确比例：返回 None，原文保留在 raw_text。
_QUALITATIVE_RE = re.compile(
    r"不足|不低于|不少于|不超过|不高于|不大于|低于|小于|大于|高于|超过|逾|约|近|左右|以上|以下|余"
)
_QUOTE_TRANSLATION = str.maketrans(
    {
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u300c": '"',
        "\u300d": '"',
        "\u300e": '"',
        "\u300f": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u201b": "'",
        "\u0060": "'",
        "\u00b4": "'",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
    }
)
#: 金额量级词，最长优先（千万 必须在 千/万 之前被匹配）。
_UNIT_TOKENS: tuple[tuple[str, int], ...] = (
    ("万亿", 12),
    ("十亿", 9),
    ("千万", 7),
    ("百万", 6),
    ("亿", 8),
    ("万", 4),
    ("千", 3),
    ("百", 2),
)
_UNIT_ONES = frozenset({"", "元", "块", "元整", "人民币", "港元", "港币", "美元", "rmb", "cny", "hkd", "usd"})


def normalize_text(text: str) -> str:
    """NFKC + 统一引号/破折号 + 去掉所有空白。用于引用逐字比对与名称比较键。"""
    folded = unicodedata.normalize("NFKC", text)
    folded = folded.translate(_QUOTE_TRANSLATION)
    return _WHITESPACE_RE.sub("", folded)


def decimal_str(value: Decimal) -> str:
    """Decimal → facts.schema.json 的十进制字符串（无科学计数法、无多余尾零）。"""
    return format(value.normalize(), "f")


def unit_multiplier(unit_text: str) -> Decimal:
    """原文单位 → 换算到基准货币单位的乘数（万元 → 10^4，千港元 → 10^3）。"""
    unit = _WHITESPACE_RE.sub("", unicodedata.normalize("NFKC", unit_text)).lower()
    if unit in _UNIT_ONES:
        return Decimal(1)
    for token, exponent in _UNIT_TOKENS:
        if token in unit:
            return Decimal(10) ** exponent
    if unit.endswith(("元", "币", "usd", "hkd", "cny", "rmb")):
        return Decimal(1)
    raise ValueError(f"unknown amount unit: {unit_text!r}")


def normalize_amount(text: str, unit_text: str = "") -> Decimal:
    """金额换算成基准单位（元/港元/美元）的 Decimal。

    `normalize_amount("1,234.56", "万元") == Decimal("12345600")`。
    """
    raw = _WHITESPACE_RE.sub("", unicodedata.normalize("NFKC", text))
    raw = raw.replace(",", "")
    match = _NUMBER_RE.search(raw)
    if match is None:
        raise ValueError(f"no amount in {text!r}")
    try:
        value = Decimal(match.group())
    except InvalidOperation as exc:  # pragma: no cover - regex already guarantees a number
        raise ValueError(f"invalid amount {text!r}") from exc
    amount = value * unit_multiplier(unit_text)
    if amount == amount.to_integral_value():
        return amount.to_integral_value()
    return amount


def normalize_ratio(text: str | None) -> Decimal | None:
    """比例原文 → 0–1 的 Decimal；定性表述或无法解析时返回 None（原文由调用方保留）。"""
    if text is None:
        return None
    raw = _WHITESPACE_RE.sub("", unicodedata.normalize("NFKC", text))
    if not raw:
        return None
    if _QUALITATIVE_RE.search(raw):
        return None
    has_percent = "%" in raw
    match = _NUMBER_RE.search(raw.replace("%", ""))
    if match is None:
        return None
    try:
        value = Decimal(match.group())
    except InvalidOperation:  # pragma: no cover - regex already guarantees a number
        return None
    if has_percent:
        value = value / Decimal(100)
    elif value > 1:
        value = value / Decimal(100)
    if value < 0 or value > 1:
        return None
    return value


def ratio_payload(text: str) -> dict[str, str]:
    """facts.schema.json#/$defs/ratio payload；无法解析为数字时只保留 raw_text。

    注意：`ratio` 的 schema 要求 `value`，所以返回字典里没有 `value` 时调用方不得把它写进
    `facts.payload`；原文（raw_text）留给复核，或写进该 kind 的 `note`。
    """
    payload = {"raw_text": text.strip()}
    value = normalize_ratio(text)
    if value is not None:
        payload["value"] = decimal_str(value)
    return payload
