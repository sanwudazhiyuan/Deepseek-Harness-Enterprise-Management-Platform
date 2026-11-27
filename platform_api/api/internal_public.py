"""ForwardAuth gate consulted by Traefik before proxying to a dsh instance.

Traefik calls ``GET /internal/forward-auth`` with the browser's cookies and the
original request path in ``X-Forwarded-Uri``. The endpoint answers with a bare
status code: 401 for a missing/invalid session or inactive user, 403 for a bad
path, a foreign instance, an inactive project or a missing entitlement, 404 for
an unknown or non-serving instance, 503 while an instance is stopping or in
error, and 200 (with ``Cache-Control: no-store``) when the request may pass.
Password-change state is deliberately not checked here: the gate only decides
reachability of an already-provisioned instance, not API access.
"""

from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, Request, Response
from sqlalchemy import select

from platform_api.security.sessions import SESSION_COOKIE, load_session
from platform_api.services.entitlements import can_access_project
from platform_api.services.project_keys import ensure_service_user, resolve_key
from platform_core.models import Instance, Project, User

router = APIRouter(tags=["internal-public"])
INSTANCE_PATH = re.compile(r"^/dsh/([0-9a-fA-F-]{36})(?:/|$)")


@router.get("/internal/forward-auth")
async def forward_auth(request: Request) -> Response:
    token = request.cookies.get(SESSION_COOKIE, "")
    factory = request.app.state.sessionmaker
    async with factory() as db:
        session_row = await load_session(db, token)
        #: Set only on the Bearer branch: the instance must also belong to the
        #: key's project, not merely to the key's service account.
        key_project: Project | None = None
        if session_row is not None:
            user = await db.get(User, session_row.user_id)
            if user is None or user.status != "active":
                return Response(status_code=401)
        else:
            # M2M callers authenticate with a project Bearer key. The session
            # cookie always takes precedence, so an ambient browser session is
            # never narrowed (or widened) by a credential the platform did not
            # inject.
            scheme, _, raw = request.headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not raw.strip():
                return Response(status_code=401)
            resolved = await resolve_key(db, raw.strip(), touch=False)
            if resolved is None:
                return Response(status_code=401)
            _key, key_project, service_user = resolved
            # Re-synchronise membership on every check: a wholesale group
            # member replacement must not strand M2M until the next open. The
            # write only happens when the set actually changed, and touches no
            # per-request ``last_used_at`` (this gate runs on every asset
            # request).
            user = await ensure_service_user(db, key_project)
            if user.id != service_user.id:  # pragma: no cover - link repair path
                return Response(status_code=401)

        uri = request.headers.get("x-forwarded-uri", "")
        match = INSTANCE_PATH.match(uri)
        if match is None:
            return Response(status_code=403)
        try:
            public_id = uuid.UUID(match.group(1))
        except ValueError:
            return Response(status_code=404)
        instance = await db.scalar(select(Instance).where(Instance.public_id == public_id))
        if instance is None:
            return Response(status_code=404)
        # A browser session may only reach its own instance. A project key is
        # authorized by project ownership instead: the instance may well have
        # been provisioned from the admin console, so its user_id is not the
        # key's service account, and requiring that equality locked every
        # external caller out with the same 403 an invalid key gets.
        if key_project is None and instance.user_id != user.id:
            return Response(status_code=403)
        if key_project is not None and instance.project_id != key_project.id:
            return Response(status_code=403)
        if instance.state in {"stopping", "error"}:
            return Response(status_code=503, content=b"instance is restarting")
        if instance.state not in {"running", "stale"}:
            return Response(status_code=404)
        project = await db.get(Project, instance.project_id)
        if project is None or project.status != "active":
            return Response(status_code=403)
        if not await can_access_project(db, user, project.id):
            return Response(status_code=403)
        await db.commit()

    activity = getattr(request.app.state, "activity", None)
    if activity is not None:
        await activity.touch(str(instance.id))
    return Response(status_code=200, headers={"Cache-Control": "no-store"})
