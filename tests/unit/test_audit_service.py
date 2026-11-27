import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.audit import record, redact
from platform_core.models import AuditEvent


def test_redact_replaces_secret_keys_and_bearer_tokens():
    detail = {
        "password": "hunter2",
        "nested": {"api_key": "sk-123", "safe": "visible"},
        "header": "Authorization: Bearer abc",
        "items": [{"cookie": "dsh-auth-x"}],
    }
    clean = redact(detail)
    assert clean["password"] == "***"
    assert clean["nested"]["api_key"] == "***"
    assert clean["nested"]["safe"] == "visible"
    assert clean["header"] == "***"
    assert clean["items"][0]["cookie"] == "***"


def test_redact_masks_a_dsh_cookie_pair_inside_a_log_string():
    clean = redact({"note": "forwarded dsh-auth-abc=secretvalue; path=/"})
    assert clean["note"] == "forwarded dsh-auth-abc=***; path=/"


def test_redact_does_not_mutate_the_input():
    detail = {"nested": {"password": "hunter2"}}
    redact(detail)
    assert detail["nested"]["password"] == "hunter2"


async def test_record_writes_structured_row(async_session: AsyncSession):
    await record(
        async_session,
        action="user.create",
        actor_type="user",
        target_type="user",
        target_id="u1",
        detail={"username": "alice", "password": "x"},
        ip="127.0.0.1",
        user_agent="pytest",
    )
    await async_session.commit()
    row = (await async_session.execute(sqlalchemy.select(AuditEvent))).scalar_one()
    assert row.action == "user.create"
    assert row.detail["password"] == "***"
    assert row.detail["username"] == "alice"


def test_redact_covers_the_new_secret_keys():
    clean = redact(
        {
            "new_password": "x",
            "current_password": "y",
            "csrf_token": "z",
            "x-api-key": "k",
            "dshp_session": "s",
            "nested": ("secret-value", "visible"),
        }
    )
    assert clean["new_password"] == "***"
    assert clean["current_password"] == "***"
    assert clean["csrf_token"] == "***"
    assert clean["x-api-key"] == "***"
    assert clean["dshp_session"] == "***"
    assert clean["nested"] == ["secret-value", "visible"]


def test_redact_masks_platform_cookies_and_token_parameters():
    clean = redact(
        {"note": "Cookie: dshp_session=abc; dshp_csrf=def; see https://x/?token=ghi&ok=1"}
    )
    assert "abc" not in clean["note"]
    assert "def" not in clean["note"]
    assert "ghi" not in clean["note"]
