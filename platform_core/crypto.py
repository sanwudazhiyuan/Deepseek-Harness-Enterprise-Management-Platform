"""Reversible secret storage and request-signing helpers.

Secrets are encrypted with AES-256-GCM. Every message gets a fresh 12-byte
random nonce, stored in front of the ciphertext and authentication tag. The
master key is supplied by the deployment as ``PLATFORM_MASTER_KEY`` and must
be base64-encoded 32 bytes; it is never logged and is kept only inside the
AEAD object.

Plaintext must never be logged. Because GCM authenticates with a single key,
a wrong master key and a tampered payload are indistinguishable by design:
both surface as :class:`cryptography.exceptions.InvalidTag`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NONCE_BYTES = 12
_TAG_BYTES = 16
_KEY_BYTES = 32
_MIN_PAYLOAD_BYTES = _NONCE_BYTES + _TAG_BYTES
_MIN_TOKEN_BYTES = 16


class SecretBox:
    """AES-256-GCM encryption of strings with a fixed master key."""

    def __init__(self, master_key_b64: str) -> None:
        if not isinstance(master_key_b64, str):
            raise ValueError("master key must be a base64-encoded string")
        try:
            key = base64.b64decode(master_key_b64.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("master key must be valid base64") from exc
        if len(key) != _KEY_BYTES:
            raise ValueError(f"master key must decode to exactly {_KEY_BYTES} bytes")
        self._aead = AESGCM(key)

    def encrypt(self, plaintext: str) -> str:
        """Encrypt ``plaintext`` with a fresh nonce.

        Returns base64 of ``nonce || ciphertext || tag``.
        """
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = self._aead.encrypt(nonce, plaintext.encode("utf-8"), None)
        return base64.b64encode(nonce + ciphertext).decode("ascii")

    def decrypt(self, payload: str) -> str:
        """Decrypt a payload produced by :meth:`encrypt`.

        Invalid base64 or a payload too short to hold a nonce, ciphertext, and
        authentication tag raises :class:`ValueError`; callers should treat
        that as corruption.
        Tampering and a wrong master key propagate
        :class:`cryptography.exceptions.InvalidTag`.
        """
        try:
            raw = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("payload must be valid base64") from exc
        if len(raw) < _MIN_PAYLOAD_BYTES:
            raise ValueError("payload too short to contain nonce, ciphertext, and tag")
        nonce, ciphertext = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        return self._aead.decrypt(nonce, ciphertext, None).decode("utf-8")


def generate_token(nbytes: int = 32) -> str:
    """Return a URL-safe random token from ``nbytes`` bytes of entropy."""
    if isinstance(nbytes, bool) or not isinstance(nbytes, int) or nbytes < _MIN_TOKEN_BYTES:
        raise ValueError(f"nbytes must be an int of at least {_MIN_TOKEN_BYTES}")
    return secrets.token_urlsafe(nbytes)


def sha256_hex(value: str) -> str:
    """Return the lowercase hex SHA-256 digest of ``value``'s UTF-8 bytes."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def verify_hmac(secret: str, body: bytes, signature: str) -> bool:
    """Check ``signature`` against the hex HMAC-SHA256 of ``body``.

    The comparison is constant-time over ASCII bytes. A signature that is not
    ASCII or whose length does not match is rejected with ``False`` rather
    than raising. An empty or non-string secret is a configuration error and
    raises :class:`ValueError` instead of authorizing forged signatures.
    """
    if not isinstance(secret, str) or not secret:
        raise ValueError("secret must be a non-empty string")
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    try:
        provided = signature.encode("ascii")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(expected.encode("ascii"), provided)
