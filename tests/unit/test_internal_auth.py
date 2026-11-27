"""Instance authentication for the internal lease listener (spec §10.5).

The bearer and the HMAC secret are the only things an instance holds. These
tests pin the three checks that must all pass — active key, bearer hash,
body signature — and that a failure of any one of them is the same generic
``401``. The service token is the platform API's separate credential, and an
unset one must authorize nobody.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.internal_auth import KEY_PREFIX_LENGTH, authenticate_instance, require_service_token
from platform_core.crypto import SecretBox, sha256_hex
from platform_core.errors import ApiError
from platform_core.models import Group, Instance, InstanceApiKey, Project, User

TEST_MASTER_KEY = base64.b64encode(b"k" * 32).decode("ascii")
BEARER = "dshp_instance_" + "a" * 40
SECRET = "s3cret-hmac-key"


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


def _sign(body: bytes, secret: str = SECRET) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


async def test_valid_bearer_and_signature(async_session: AsyncSession) -> None:
    instance, box = await _seed(async_session)
    body = b'{"session_id":"s"}'

    found = await authenticate_instance(
        async_session, token=BEARER, body=body, signature=_sign(body), box=box
    )

    assert found.id == instance.id


async def test_last_used_is_refreshed(async_session: AsyncSession) -> None:
    _, box = await _seed(async_session)
    body = b"{}"

    await authenticate_instance(
        async_session, token=BEARER, body=body, signature=_sign(body), box=box
    )

    key = await async_session.scalar(select(InstanceApiKey))
    assert key is not None
    assert key.last_used_at is not None


async def test_bad_signature_is_rejected(async_session: AsyncSession) -> None:
    _, box = await _seed(async_session)

    with pytest.raises(ApiError) as excinfo:
        await authenticate_instance(
            async_session, token=BEARER, body=b"{}", signature="0" * 64, box=box
        )

    assert excinfo.value.status_code == 401
    assert excinfo.value.code == "authentication_error"


async def test_signature_for_a_different_body_is_rejected(async_session: AsyncSession) -> None:
    _, box = await _seed(async_session)
    # A replay of a signature captured from another request must not verify.
    with pytest.raises(ApiError):
        await authenticate_instance(
            async_session,
            token=BEARER,
            body=b'{"session_id":"other"}',
            signature=_sign(b'{"session_id":"s"}'),
            box=box,
        )


async def test_unknown_bearer_is_rejected(async_session: AsyncSession) -> None:
    _, box = await _seed(async_session)

    with pytest.raises(ApiError) as excinfo:
        await authenticate_instance(
            async_session,
            token="dshp_instance_" + "b" * 40,
            body=b"{}",
            signature=_sign(b"{}"),
            box=box,
        )

    assert excinfo.value.message == "invalid instance token"


async def test_revoked_key_is_rejected(async_session: AsyncSession) -> None:
    _, box = await _seed(async_session, status="revoked")

    with pytest.raises(ApiError):
        await authenticate_instance(
            async_session, token=BEARER, body=b"{}", signature=_sign(b"{}"), box=box
        )


def test_secret_compares_safely() -> None:
    require_service_token("abc", "abc")
    with pytest.raises(ApiError):
        require_service_token("abc", "def")
    with pytest.raises(ApiError):
        require_service_token("", "abc")
    with pytest.raises(ApiError):
        require_service_token("abc", "")
