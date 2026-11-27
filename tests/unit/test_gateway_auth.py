"""Virtual-key authentication for the model gateway.

A virtual key maps a request to its (instance, user, project, group) context.
Only active keys on servable instances of active projects may authenticate;
error messages never echo key material.
"""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.auth import authenticate_key, extract_presented_key, parse_virtual_key
from platform_core.crypto import generate_token, sha256_hex
from platform_core.errors import ApiError
from platform_core.models import Group, Instance, Project, User, VirtualKey


async def _seed(session: AsyncSession, status: str = "active") -> str:
    user = User(username="u", password_hash="x")
    project = Project(key="p", name="P")
    group = Group(name="g")
    session.add_all([user, project, group])
    await session.flush()
    instance = Instance(
        public_id=uuid.UUID("01990000-0000-7000-8000-000000000001"),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
        state="running",
    )
    session.add(instance)
    await session.flush()
    key_id = "abcd1234"
    secret = generate_token(32)
    full = f"dshp_{key_id}_{secret}"
    session.add(
        VirtualKey(
            instance_id=instance.id,
            key_prefix=f"dshp_{key_id}_",
            key_hash=sha256_hex(full),
            status=status,
        )
    )
    await session.commit()
    return full


def test_parse_virtual_key_rejects_bad_format() -> None:
    with pytest.raises(ApiError) as exc:
        parse_virtual_key("sk-123")
    assert exc.value.code == "authentication_error"


def test_parse_virtual_key_returns_prefix_and_stripped_key() -> None:
    prefix, full = parse_virtual_key("  dshp_abcd1234_secret  ")
    assert prefix == "dshp_abcd1234_"
    assert full == "dshp_abcd1234_secret"


@pytest.mark.asyncio
async def test_authenticate_active_key(async_session: AsyncSession):
    full = await _seed(async_session)
    context = await authenticate_key(async_session, full)
    assert context.project_key == "p"
    assert context.project_name == "P"
    assert context.instance_public_id == "01990000-0000-7000-8000-000000000001"
    instance = (await async_session.execute(select(Instance))).scalar_one()
    assert context.instance_id == instance.id
    assert context.user_id == instance.user_id
    assert context.project_id == instance.project_id
    assert context.group_id == instance.group_id


@pytest.mark.asyncio
async def test_revoked_key_is_rejected(async_session: AsyncSession):
    full = await _seed(async_session, status="revoked")
    with pytest.raises(ApiError) as exc:
        await authenticate_key(async_session, full)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_stopped_instance_key_is_rejected(async_session: AsyncSession):
    full = await _seed(async_session)
    instance = (await async_session.execute(select(Instance))).scalar_one()
    instance.state = "stopped"
    await async_session.commit()
    with pytest.raises(ApiError) as exc:
        await authenticate_key(async_session, full)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_stale_instance_key_is_accepted(async_session: AsyncSession):
    full = await _seed(async_session)
    instance = (await async_session.execute(select(Instance))).scalar_one()
    instance.state = "stale"
    await async_session.commit()
    context = await authenticate_key(async_session, full)
    assert context.instance_id == instance.id


@pytest.mark.asyncio
async def test_wrong_secret_is_rejected(async_session: AsyncSession) -> None:
    full = await _seed(async_session)
    with pytest.raises(ApiError) as exc:
        await authenticate_key(async_session, full + "x")
    assert exc.value.status_code == 401
    assert exc.value.code == "authentication_error"
    assert full not in str(exc.value)


@pytest.mark.asyncio
async def test_unknown_prefix_is_rejected(async_session: AsyncSession) -> None:
    await _seed(async_session)
    with pytest.raises(ApiError) as exc:
        await authenticate_key(async_session, f"dshp_ffffffff_{generate_token(32)}")
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_archived_project_key_is_rejected(async_session: AsyncSession) -> None:
    full = await _seed(async_session)
    project = (await async_session.execute(select(Project))).scalar_one()
    project.status = "archived"
    await async_session.commit()
    with pytest.raises(ApiError) as exc:
        await authenticate_key(async_session, full)
    assert exc.value.status_code == 403
    assert exc.value.code == "permission_error"


def test_extract_presented_key_prefers_x_api_key() -> None:
    headers = {"x-api-key": "dshp_abcd1234_secret", "authorization": "Bearer other"}
    assert extract_presented_key(headers) == "dshp_abcd1234_secret"


def test_extract_presented_key_accepts_bearer() -> None:
    headers = {"authorization": "Bearer dshp_abcd1234_secret"}
    assert extract_presented_key(headers) == "dshp_abcd1234_secret"


def test_extract_presented_key_accepts_lowercase_bearer() -> None:
    headers = {"authorization": "bearer dshp_abcd1234_secret"}
    assert extract_presented_key(headers) == "dshp_abcd1234_secret"


def test_extract_presented_key_falls_back_when_x_api_key_empty() -> None:
    headers = {"x-api-key": "", "authorization": "Bearer dshp_abcd1234_secret"}
    assert extract_presented_key(headers) == "dshp_abcd1234_secret"


def test_extract_presented_key_requires_a_key() -> None:
    with pytest.raises(ApiError) as exc:
        extract_presented_key({})
    assert exc.value.status_code == 401
    assert exc.value.code == "authentication_error"
