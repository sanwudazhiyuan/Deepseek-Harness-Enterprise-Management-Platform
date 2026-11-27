"""The policy snapshot the instance plugin caches (spec §7.4, §10.5).

One object answers everything the plugin needs to enforce policy locally:
project identity, quota, tool rules, approval mode, redaction patterns, the
archive switch, and the live queue state. It is built per request — never
cached on the server — because the plugin's whole safety model rests on the
snapshot it holds being the platform's current answer.

Queue state is not derivable from the database (the scheduler owns it), so it
is asked of the gateway. A gateway that cannot answer yields ``unknown``
rather than a guess.
"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.quota import snapshot
from platform_core.config import PlatformConfig
from platform_core.models import Instance, Project
from platform_core.timeutil import utcnow

#: Tools a project gets when it never configured a tool policy. The defaults
#: are the read/write set the product documents; destructive or outbound tools
#: are denied.
DEFAULT_ALLOWED_TOOLS = ["bash", "read", "write", "edit", "glob", "grep", "skill"]
DEFAULT_DENIED_TOOLS = ["computer_use", "browser_use"]

_QUEUE_STATE_TIMEOUT = 2.0


async def fetch_queue_state(config: PlatformConfig, instance_id: object) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=_QUEUE_STATE_TIMEOUT) as client:
            response = await client.get(
                f"{config.gateway_internal_url.rstrip('/')}/internal/queue/state",
                params={"instance_id": str(instance_id)},
                headers={"X-Platform-Service-Token": config.service_token},
            )
        if response.status_code == 200:
            payload = response.json()
            if isinstance(payload, dict):
                return payload
    except (httpx.HTTPError, ValueError):
        pass
    return {"state": "unknown", "position": None}


async def build_policy_snapshot(
    db: AsyncSession,
    instance: Instance,
    project: Project,
    *,
    queue_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    quota = await snapshot(db, project)
    tools = project.tool_policy or {}
    mode = "denylist" if tools.get("mode") == "denylist" else "allowlist"
    allowed = tools.get("allowed", DEFAULT_ALLOWED_TOOLS)
    denied = tools.get("denied", DEFAULT_DENIED_TOOLS)
    approval = project.approval_policy or {}
    queue = queue_state or {"state": "none", "position": None}
    return {
        "schema_version": 1,
        "instance_id": str(instance.id),
        "project": {
            "id": str(project.id),
            "key": project.key,
            "name": project.name,
            "quota": {
                "period_start": quota.period_start.isoformat(),
                "token_limit": quota.token_limit,
                "token_used": quota.token_used,
                "quota_tokens": quota.token_used,
                "reset_at": quota.reset_at.isoformat(),
            },
        },
        "tools": {"mode": mode, "allowed": list(allowed), "denied": list(denied)},
        "approval": {
            "mode": str(approval.get("mode", "ask")),
            "policy": approval,
        },
        "redaction": {"patterns": list(project.redaction_patterns or [])},
        "archive": {"system_prompts": bool(project.archive_system_prompts)},
        "queue": {
            "state": str(queue.get("state", "none")),
            "position": queue.get("position"),
            "lease_session_id": None,
        },
        "generated_at": utcnow().isoformat(),
    }
