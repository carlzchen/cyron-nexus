"""Application-level encryption for private data (data-model.md#bank_accounts). Worker-owned (task common-storage)."""

from __future__ import annotations

import base64
import binascii
import hmac
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from nexus_common.config import get_settings

NONCE_SIZE = 12
KEY_SIZE = 32
_HMAC_INFO = b"nexus-hmac"


def _data_key() -> bytes:
    """Decode settings.data_key; refuse anything that is not exactly 32 bytes (no silent weakening)."""
    encoded = get_settings().data_key.get_secret_value().strip()
    if not encoded:
        raise ValueError("NEXUS_DATA_KEY is not set; it must be a base64-encoded 32-byte key")
    try:
        key = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("NEXUS_DATA_KEY must be valid base64") from exc
    if len(key) != KEY_SIZE:
        raise ValueError(f"NEXUS_DATA_KEY must decode to exactly {KEY_SIZE} bytes, got {len(key)}")
    return key


def encrypt(plaintext: str) -> bytes:
    """AES-256-GCM with settings.data_key (base64, 32 bytes); output = 12-byte nonce || ciphertext||tag."""
    nonce = secrets.token_bytes(NONCE_SIZE)
    return nonce + AESGCM(_data_key()).encrypt(nonce, plaintext.encode("utf-8"), None)


def decrypt(blob: bytes) -> str:
    if len(blob) <= NONCE_SIZE:
        raise ValueError("ciphertext is too short to contain a nonce and an authentication tag")
    nonce, ciphertext = blob[:NONCE_SIZE], blob[NONCE_SIZE:]
    try:
        plaintext = AESGCM(_data_key()).decrypt(nonce, ciphertext, None)
    except InvalidTag as exc:
        raise ValueError("ciphertext failed authentication (wrong data key or corrupted data)") from exc
    return plaintext.decode("utf-8")


def hmac_hash(value: str) -> str:
    """HMAC-SHA256 hex with a subkey derived from data_key via HKDF(info=b'nexus-hmac'); normalises whitespace."""
    subkey = HKDF(algorithm=hashes.SHA256(), length=KEY_SIZE, salt=None, info=_HMAC_INFO).derive(_data_key())
    normalised = "".join(value.split())
    return hmac.new(subkey, normalised.encode("utf-8"), "sha256").hexdigest()
