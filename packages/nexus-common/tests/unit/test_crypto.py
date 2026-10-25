"""Unit tests for nexus_common.crypto (task T04 AC1, AC2 and the data_key edge case)."""

from __future__ import annotations

import base64

import pytest

from nexus_common.config import get_settings
from nexus_common.crypto import decrypt, encrypt, hmac_hash

GOOD_KEY = base64.b64encode(bytes(range(32))).decode()


@pytest.fixture(autouse=True)
def _data_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_DATA_KEY", GOOD_KEY)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def use_key(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("NEXUS_DATA_KEY", value)
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "6222 0000 1111 2222",
        "招商银行深圳分行营业部",
        "a" * 10_000,
        "line1\nline2\ttabbed",
    ],
)
def test_encrypt_decrypt_roundtrip(value: str) -> None:
    """AC1: decrypt(encrypt(s)) == s for arbitrary strings."""
    assert decrypt(encrypt(value)) == value


def test_encrypt_is_randomised() -> None:
    """AC1: two encryptions of the same plaintext differ (fresh 12-byte nonce each time)."""
    first = encrypt("6222000011112222")
    second = encrypt("6222000011112222")

    assert first != second
    assert first[:12] != second[:12]
    assert decrypt(first) == decrypt(second) == "6222000011112222"


def test_encrypt_output_layout_is_nonce_then_ciphertext() -> None:
    blob = encrypt("abc")

    assert len(blob) == 12 + len("abc") + 16  # nonce || ciphertext || GCM tag


def test_decrypt_rejects_tampered_ciphertext() -> None:
    blob = bytearray(encrypt("6222000011112222"))
    blob[-1] ^= 0xFF

    with pytest.raises(ValueError, match="authentication"):
        decrypt(bytes(blob))


def test_decrypt_rejects_a_different_key(monkeypatch: pytest.MonkeyPatch) -> None:
    blob = encrypt("6222000011112222")
    use_key(monkeypatch, base64.b64encode(b"\x01" * 32).decode())

    with pytest.raises(ValueError, match="authentication"):
        decrypt(blob)


def test_decrypt_rejects_truncated_blob() -> None:
    with pytest.raises(ValueError, match="too short"):
        decrypt(b"too-short")


@pytest.mark.parametrize(
    ("value", "exact_length"),
    [
        ("62220000", "62220000"),
        ("6222 0000", "62220000"),
        ("6222  0000\n", "62220000"),
        ("\t6222\u30000000 ", "62220000"),
    ],
)
def test_hmac_hash_ignores_whitespace(value: str, exact_length: str) -> None:
    """AC2: values that differ only in whitespace hash identically."""
    assert hmac_hash(value) == hmac_hash(exact_length)


def test_hmac_hash_is_stable_and_distinguishes_values() -> None:
    digest = hmac_hash("6222000011112222")

    assert digest == hmac_hash("6222000011112222")
    assert len(digest) == 64
    int(digest, 16)  # hex
    assert digest != hmac_hash("6222000011112223")


def test_hmac_hash_is_not_a_plain_sha256_of_the_value() -> None:
    """The HMAC subkey must actually be used, not just the normalised value."""
    import hashlib

    value = "6222000011112222"
    assert hmac_hash(value) != hashlib.sha256(value.encode()).hexdigest()


@pytest.mark.parametrize(
    "bad_key",
    [
        "",  # unset
        "   ",  # blank
        "not-base64!!",  # undecodable
        base64.b64encode(b"short").decode(),  # 5 bytes
        base64.b64encode(b"x" * 16).decode(),  # AES-128 length must not be silently accepted
        base64.b64encode(b"x" * 31).decode(),
        base64.b64encode(b"x" * 33).decode(),
    ],
)
def test_bad_data_key_raises_instead_of_weakening(monkeypatch: pytest.MonkeyPatch, bad_key: str) -> None:
    """Edge case: empty or non-32-byte data_key raises a clear error, never falls back to a weak key."""
    use_key(monkeypatch, bad_key)

    with pytest.raises(ValueError, match="NEXUS_DATA_KEY"):
        encrypt("6222000011112222")
    with pytest.raises(ValueError, match="NEXUS_DATA_KEY"):
        hmac_hash("6222000011112222")


def test_each_data_key_is_a_distinct_hmac_key(monkeypatch: pytest.MonkeyPatch) -> None:
    first = hmac_hash("6222000011112222")
    use_key(monkeypatch, base64.b64encode(bytes(range(1, 33))).decode())

    assert hmac_hash("6222000011112222") != first
