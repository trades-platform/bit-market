"""Symmetric encryption for secrets stored at rest (e.g. provider API keys).

Keys are encrypted with Fernet (authenticated symmetric encryption) using a key
derived from the application's ``encryption_key`` setting. The same application
secret both encrypts and decrypts, so rotating the secret renders previously
stored ciphertext undecryptable -- callers must re-enter affected secrets.
"""

from __future__ import annotations

import base64
import hashlib
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings


class EncryptionError(Exception):
    """Raised when a secret cannot be encrypted or decrypted."""


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    secret = get_settings().encryption_key
    if not secret:
        raise EncryptionError("ENCRYPTION_KEY must be set to store secrets")
    # Derive a stable 32-byte Fernet key from an arbitrary secret string.
    digest = hashlib.sha256(secret.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(plaintext: str) -> str:
    """Encrypt a plaintext secret, returning urlsafe ciphertext."""
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str) -> str:
    """Decrypt ciphertext produced by :func:`encrypt`."""
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken as exc:
        raise EncryptionError(
            "Failed to decrypt secret; the encryption key may have changed"
        ) from exc


def mask_secret(plaintext: str, visible: int = 4) -> str:
    """Return a masked hint exposing only the last ``visible`` characters.

    Secrets no longer than ``visible`` are fully masked (no characters revealed),
    so a short secret is never leaked in full via its hint."""
    if not plaintext:
        return ""
    if len(plaintext) <= visible:
        return "\u2022\u2022\u2022\u2022"
    return f"\u2022\u2022\u2022\u2022{plaintext[-visible:]}"
