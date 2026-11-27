"""Shared instance authentication, exercised through the platform API's import.

The implementation lives in ``platform_core`` because the gateway and the
platform API both accept instance credentials and must agree. These tests pin
the API-side import path and the bearer-only mode the policy route uses.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.instance_auth import KEY_PREFIX_LENGTH, authenticate_instance
from platform_core.crypto import SecretBox, sha256_hex
from platform_core.errors import ApiError
from platform_core.models import Group, Instance, InstanceApiKey, Project, User

TEST_MASTER_KEY = base64.b64encode(b"k" * 32).decode("ascii")
BEARER = "dshp_" + "b" * 40
SECRET = "s3cret"


async def _seed(session: AsyncSession, *, status: str = "active") -> tuple[Instance, SecretBox]:
    box = SecretBox(TEST_MASTER_KEY)
    user = User(username="u", password_hash="x")
    project = Project(key="p", name="P")
    group = Group(name="g")
    session.add_all([user, project, group])
    await session.flush()
    instance = Instance(
        public_id=uuid.uuid4(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
        state="running",
    )
    session.add(instance)
    await session.flush()
    session.add(
        InstanceApiKey(
            instance_id=instance.id,
            key_prefix=BEARER[:KEY_PREFIX_LENGTH],
            bearer_hash=sha256_hex(BEARER),
            hmac_secret_encrypted=box.encrypt(SECRET),
            status=status,
        )
    )
    await session.commit()
    return instance, box


def _sign(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


async def test_valid_signature(async_session: AsyncSession) -> None:
    instance, box = await _seed(async_session)
    body = b'{"a":1}'

    found = await authenticate_instance(
        async_session, token=BEARER, body=body, signature=_sign(body), box=box
    )

    assert found.id == instance.id


async def test_wrong_signature_is_rejected(async_session: AsyncSession) -> None:
    _, box = await _seed(async_session)

    with pytest.raises(ApiError) as excinfo:
        await authenticate_instance(async_session, token=BEARER, body=b"{}", signature="x", box=box)

    assert excinfo.value.status_code == 401


async def test_bearer_only_mode_skips_the_signature(async_session: AsyncSession) -> None:
    instance, box = await _seed(async_session)

    found = await authenticate_instance(
        async_session,
        token=BEARER,
        body=b"",
        signature="",
        box=box,
        require_signature=False,
    )

    assert found.id == instance.id


async def test_revoked_key_is_rejected_even_without_a_signature(
    async_session: AsyncSession,
) -> None:
    _, box = await _seed(async_session, status="revoked")

    with pytest.raises(ApiError):
        await authenticate_instance(
            async_session,
            token=BEARER,
            body=b"",
            signature="",
            box=box,
            require_signature=False,
        )
