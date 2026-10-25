"""Application-level encryption for private data (data-model.md#bank_accounts). Worker-owned (task common-storage)."""

from __future__ import annotations


def encrypt(plaintext: str) -> bytes:
    """AES-256-GCM with settings.data_key (base64, 32 bytes); output = 12-byte nonce || ciphertext||tag."""
    raise NotImplementedError("task common-storage")


def decrypt(blob: bytes) -> str:
    raise NotImplementedError("task common-storage")


def hmac_hash(value: str) -> str:
    """HMAC-SHA256 hex with a subkey derived from data_key via HKDF(info=b'nexus-hmac'); normalises whitespace."""
    raise NotImplementedError("task common-storage")
