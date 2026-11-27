"""Internal control routes for instances (spec §10.4, §10.5).

Served only on the network-isolated internal listener: the policy snapshot,
event ingest, and the plugin's status report. Every route authenticates the
instance bearer; the two that change state also require a body signature.

The signature is verified over the body *as received*. That matters for gzip:
the plugin signs the compressed bytes, so the route must not decompress
before checking, and it must decompress before parsing.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.security.ratelimit import SlidingWindowLimiter
from platform_api.services.audit import record as audit_record
from platform_api.services.ingest import IngestService, decode_envelope
from platform_api.services.instance_auth import authenticate_instance
from platform_api.services.policy_snapshot import build_policy_snapshot, fetch_queue_state
from platform_core.errors import ApiError
from platform_core.models import Instance, InstanceEvent, Project

router = APIRouter(tags=["internal"])

#: Ingest is bursty but should not be a firehose: five batches per second per
#: instance, which is far above what a turn produces and far below a loop.
_ingest_limiters: dict[str, SlidingWindowLimiter] = defaultdict(
    lambda: SlidingWindowLimiter(limit=5, window_seconds=1.0)
)

#: Raw-body ceiling before any decode work. Sized above the plugin's 2 MiB
#: decoded cap so a legitimate compressed batch never trips it.
_MAX_RAW_BYTES = 4 * 1024 * 1024

#: Plugin status reports are a few hundred bytes; 64 KiB is generous.
_MAX_STATUS_BYTES = 64 * 1024


def _bearer(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise ApiError(401, "authentication_error", "missing instance token")
    return value.strip()


async def _authenticated_instance(
    request: Request,
    db: AsyncSession,
    *,
    path_instance_id: uuid.UUID | None = None,
    require_signature: bool = True,
    body: bytes = b"",
    signature: str = "",
) -> Instance:
    instance = await authenticate_instance(
        db,
        token=_bearer(request),
        body=body,
        signature=signature,
        box=request.app.state.secret_box,
        require_signature=require_signature,
    )
    if path_instance_id is not None and instance.id != path_instance_id:
        # A valid token for instance A must not read or write instance B, even
        # though both are "instances" to the authenticator.
        raise ApiError(403, "instance_mismatch")
    return instance


@router.get("/internal/instances/{instance_id}/policy")
async def policy(instance_id: uuid.UUID, request: Request) -> dict[str, Any]:
    async with request.app.state.sessionmaker() as db:
        instance = await _authenticated_instance(
            request, db, path_instance_id=instance_id, require_signature=False
        )
        project = await db.get(Project, instance.project_id)
        if project is None:
            raise ApiError(404, "project_not_found")
        queue_state = await fetch_queue_state(request.app.state.config, instance.id)
        snapshot = await build_policy_snapshot(db, instance, project, queue_state=queue_state)
        await db.commit()
    return snapshot


@router.post("/internal/ingest/events")
async def ingest_events(request: Request) -> dict[str, int]:
    raw = await request.body()
    if len(raw) > _MAX_RAW_BYTES:
        raise ApiError(413, "batch_too_large")
    signature = request.headers.get("x-platform-signature", "")
    async with request.app.state.sessionmaker() as db:
        instance = await _authenticated_instance(request, db, body=raw, signature=signature)
        if not await _ingest_limiters[str(instance.id)].allow("ingest"):
            raise ApiError(429, "ingest_rate_limited")
        try:
            envelope = decode_envelope(raw, request.headers.get("content-encoding", ""))
        except ValueError as exc:
            raise ApiError(400, "invalid_batch", str(exc)) from exc
        claimed = envelope.get("instance_id")
        if claimed is not None and str(claimed) != str(instance.id):
            # Signed by a real instance but claiming to be another: worth an
            # audit row, since it is either a provisioning bug or an attack.
            await audit_record(
                db,
                action="ingest.instance_mismatch",
                actor_type="system",
                actor_id=instance.user_id,
                target_type="instance",
                target_id=str(instance.id),
                detail={"claimed": str(claimed)},
            )
            await db.commit()
            raise ApiError(403, "instance_mismatch")
        try:
            result = await IngestService(db, instance).ingest(envelope)
        except ValueError as exc:
            raise ApiError(400, "invalid_batch", str(exc)) from exc
        await db.commit()
    return {"accepted": result.accepted, "duplicates": result.duplicates}


@router.post("/internal/instances/{instance_id}/status")
async def plugin_status(instance_id: uuid.UUID, request: Request) -> Response:
    raw = await request.body()
    if len(raw) > _MAX_STATUS_BYTES:
        # A status report is a small JSON object; anything larger is a client
        # bug or an attempt to make this route allocate on demand.
        raise ApiError(413, "report_too_large")
    signature = request.headers.get("x-platform-signature", "")
    try:
        detail = json.loads(raw or b"{}")
    except ValueError as exc:
        raise ApiError(400, "invalid_body", "body must be JSON") from exc
    if not isinstance(detail, dict):
        raise ApiError(400, "invalid_body", "body must be a JSON object")
    async with request.app.state.sessionmaker() as db:
        instance = await _authenticated_instance(
            request, db, path_instance_id=instance_id, body=raw, signature=signature
        )
        # The report is an observation, not state: it is stored for support
        # and never read back into any decision.
        db.add(
            InstanceEvent(
                instance_id=instance.id,
                event_type="plugin_status",
                detail={key: detail[key] for key in detail if isinstance(key, str)},
            )
        )
        await db.commit()
    return Response(status_code=204)
