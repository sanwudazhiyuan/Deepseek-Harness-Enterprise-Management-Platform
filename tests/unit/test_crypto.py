from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re

import pytest
from cryptography.exceptions import InvalidTag

from platform_core.crypto import SecretBox, generate_token, sha256_hex, verify_hmac


def _base64_key(nbytes: int = 32) -> str:
    return base64.b64encode(os.urandom(nbytes)).decode("ascii")


@pytest.fixture
def box() -> SecretBox:
    return SecretBox(_base64_key())


def test_round_trip_preserves_text(box: SecretBox) -> None:
    plaintext = "🔐 secret 密钥 — ünïcode 中文 ✅"
    assert box.decrypt(box.encrypt(plaintext)) == plaintext


def test_round_trip_empty_string(box: SecretBox) -> None:
    assert box.decrypt(box.encrypt("")) == ""


def test_encrypt_uses_fresh_nonce(box: SecretBox) -> None:
    first = box.encrypt("same plaintext")
    second = box.encrypt("same plaintext")

    assert first != second
    assert box.decrypt(first) == "same plaintext"
    assert box.decrypt(second) == "same plaintext"


def test_tampered_ciphertext_raises_invalid_tag(box: SecretBox) -> None:
    payload = box.encrypt("tamper me")
    raw = bytearray(base64.b64decode(payload, validate=True))
    raw[-1] ^= 0x01
    tampered = base64.b64encode(bytes(raw)).decode("ascii")

    with pytest.raises(InvalidTag):
        box.decrypt(tampered)


def test_wrong_key_raises_invalid_tag(box: SecretBox) -> None:
    payload = box.encrypt("wrong key")

    with pytest.raises(InvalidTag):
        SecretBox(_base64_key()).decrypt(payload)


@pytest.mark.parametrize("payload", ["!!!not-base64!!!", ""])
def test_invalid_base64_payload_raises_value_error(box: SecretBox, payload: str) -> None:
    with pytest.raises(ValueError):
        box.decrypt(payload)


def test_payload_without_ciphertext_raises_value_error(box: SecretBox) -> None:
    nonce_only = base64.b64encode(os.urandom(12)).decode("ascii")

    with pytest.raises(ValueError):
        box.decrypt(nonce_only)


def test_payload_shorter_than_tag_raises_value_error(box: SecretBox) -> None:
    truncated = base64.b64encode(b"\x00" * 27).decode("ascii")

    with pytest.raises(ValueError):
        box.decrypt(truncated)


def test_payload_with_invalid_base64_character_raises_value_error(box: SecretBox) -> None:
    # Unvalidated decoding would drop "!" and yield 15 bytes, reaching AEAD and
    # raising InvalidTag instead; only the strict alphabet check rejects this.
    with pytest.raises(ValueError):
        box.decrypt("A" * 20 + "!")


def test_unpadded_payload_raises_value_error(box: SecretBox) -> None:
    # This Python decoder requires canonical padding, so removing the trailing
    # "=" from a payload is corruption rather than a valid unpadded encoding.
    payload = box.encrypt("")
    assert payload.endswith("==")

    with pytest.raises(ValueError):
        box.decrypt(payload.rstrip("="))


@pytest.mark.parametrize(
    "master_key",
    [
        "!!!not-base64!!!",
        _base64_key(16),
        _base64_key(31),
        _base64_key(33),
    ],
)
def test_invalid_master_key_raises_value_error(master_key: str) -> None:
    with pytest.raises(ValueError):
        SecretBox(master_key)


@pytest.mark.parametrize(
    "master_key",
    [base64.b64encode(os.urandom(32)), None],
    ids=["bytes", "none"],
)
def test_non_string_master_key_raises_value_error(master_key: object) -> None:
    with pytest.raises(ValueError):
        SecretBox(master_key)  # type: ignore[arg-type]


def test_master_key_with_invalid_base64_character_raises_value_error() -> None:
    # Inserting "!" leaves the 44-character key recoverable by a decoder that
    # silently drops non-alphabet characters, so only validate=True rejects it.
    valid = _base64_key()
    assert len(valid) == 44
    corrupted = valid[:10] + "!" + valid[10:]

    with pytest.raises(ValueError):
        SecretBox(corrupted)


def test_master_key_surrounding_whitespace_is_accepted() -> None:
    box = SecretBox(f"  {_base64_key()}\n")
    assert box.decrypt(box.encrypt("whitespace")) == "whitespace"


def test_generate_token_is_url_safe_and_long_enough() -> None:
    token = generate_token()

    assert re.fullmatch(r"[A-Za-z0-9_-]+", token)
    assert len(token) >= 40


def test_generate_token_is_unique() -> None:
    assert len({generate_token() for _ in range(100)}) == 100


@pytest.mark.parametrize("nbytes", [8, True])
def test_generate_token_rejects_invalid_byte_counts(nbytes: int) -> None:
    with pytest.raises(ValueError):
        generate_token(nbytes)


@pytest.mark.parametrize("value", ["", "hello", "hello 世界"])
def test_sha256_hex_matches_hashlib(value: str) -> None:
    digest = sha256_hex(value)

    assert digest == hashlib.sha256(value.encode()).hexdigest()
    assert re.fullmatch(r"[0-9a-f]+", digest)


def test_verify_hmac_accepts_valid_signature() -> None:
    secret = "hmac-secret"
    body = b'{"event":"ready"}'
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    assert verify_hmac(secret, body, signature) is True


def test_verify_hmac_rejects_empty_secret() -> None:
    body = b'{"event":"ready"}'
    signature = hmac.new(b"", body, hashlib.sha256).hexdigest()

    with pytest.raises(ValueError):
        verify_hmac("", body, signature)


@pytest.mark.parametrize("secret", [b"hmac-secret", None])
def test_verify_hmac_rejects_non_string_secret(secret: object) -> None:
    with pytest.raises(ValueError):
        verify_hmac(secret, b"body", "0" * 64)  # type: ignore[arg-type]


def test_verify_hmac_rejects_wrong_signature() -> None:
    secret = "hmac-secret"
    body = b'{"event":"ready"}'
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    wrong = signature[:-1] + ("0" if signature[-1] != "0" else "1")

    assert verify_hmac(secret, body, wrong) is False


def test_verify_hmac_rejects_non_ascii_signature() -> None:
    secret = "hmac-secret"
    body = b'{"event":"ready"}'

    assert verify_hmac(secret, body, "签名") is False


def test_verify_hmac_rejects_wrong_length_signature() -> None:
    secret = "hmac-secret"
    body = b'{"event":"ready"}'
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    assert verify_hmac(secret, body, signature[:-1]) is False
    assert verify_hmac(secret, body, signature + "a") is False
