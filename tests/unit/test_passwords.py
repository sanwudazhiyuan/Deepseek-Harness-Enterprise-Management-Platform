import pytest

from platform_api.security.passwords import (
    MIN_PASSWORD_LENGTH,
    hash_password,
    validate_password,
    verify_password,
)


def test_hash_is_not_plaintext_and_verifies():
    hashed = hash_password("correct horse battery staple")
    assert hashed != "correct horse battery staple"
    assert verify_password(hashed, "correct horse battery staple") is True
    assert verify_password(hashed, "wrong password value") is False


def test_short_password_is_rejected():
    with pytest.raises(ValueError, match="at least"):
        validate_password("short")


def test_maximum_length_is_enforced():
    with pytest.raises(ValueError, match="at most"):
        validate_password("x" * 257)


def test_minimum_constant_is_twelve():
    assert MIN_PASSWORD_LENGTH == 12
