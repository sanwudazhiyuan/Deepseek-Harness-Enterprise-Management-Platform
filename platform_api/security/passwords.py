from __future__ import annotations

import asyncio
import weakref
from functools import lru_cache
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256

_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)

#: Each verify allocates 64 MiB and burns CPU, and login is unauthenticated, so
#: concurrent verifications are capped. The cap bounds memory to
#: ``_MAX_CONCURRENT_HASHES * memory_cost`` regardless of request volume.
_MAX_CONCURRENT_HASHES = 4
#: One semaphore per event loop. A module-level semaphore binds to the loop
#: that first contends on it, which breaks any second asyncio.run (tests, CLIs).
_semaphores: weakref.WeakKeyDictionary[Any, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _hash_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(_MAX_CONCURRENT_HASHES)
        _semaphores[loop] = semaphore
    return semaphore


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"password must be at most {MAX_PASSWORD_LENGTH} characters")


def hash_password(password: str) -> str:
    validate_password(password)
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


@lru_cache(maxsize=1)
def dummy_hash() -> str:
    """A real hash of a throwaway password, used to equalize unknown-user timing."""
    return _hasher.hash("not-a-real-user-password")


async def verify_password_async(password_hash: str, password: str) -> bool:
    """Verify off the event loop, under a concurrency cap."""
    async with _hash_semaphore():
        return await asyncio.to_thread(verify_password, password_hash, password)


async def hash_password_async(password: str) -> str:
    """Hash off the event loop, under a concurrency cap."""
    async with _hash_semaphore():
        return await asyncio.to_thread(hash_password, password)
