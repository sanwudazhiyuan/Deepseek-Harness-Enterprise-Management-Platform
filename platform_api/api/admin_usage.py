"""Cross-project usage report for the admin console.

The portal answers "how much did I use"; this answers "how much did each
project/model use, when, and with how many failures" for administrators. The
payload is aggregated from the append-only ``usage_records`` table in one
grouped query, so the tiles, the chart and the table share one snapshot.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Query

from platform_api.deps import AdminUser, DbSession
from platform_api.services.usage_report import (
    REPORT_TIMEZONE,
    UsageReportError,
    build_usage_report,
)
from platform_core.errors import ApiError

router = APIRouter(prefix="/api/admin", tags=["admin-usage"])


@router.get("/usage/report")
async def usage_report(
    db: DbSession,
    _admin: AdminUser,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: Annotated[date | None, Query()] = None,
    project_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    model_key: Annotated[list[str] | None, Query()] = None,
    group_by: Annotated[Literal["model", "project"], Query()] = "model",
) -> dict[str, object]:
    """Totals, dense time buckets, and the breakdown for one filter set.

    Repeated ``project_id``/``model_key`` parameters narrow the result; an
    absent parameter means every project/model. ``to`` defaults to today and
    ``from`` to the six days before it, both in the report timezone. Unknown
    filter values are a 400: an empty dashboard must not hide a typo.
    """
    end = to or datetime.now(REPORT_TIMEZONE).date()
    start = from_ or end - timedelta(days=6)
    try:
        return await build_usage_report(
            db,
            start=start,
            end=end,
            project_ids=project_id or (),
            model_keys=model_key or (),
            group_by=group_by,
        )
    except UsageReportError as exc:
        raise ApiError(400, "invalid_field", str(exc)) from exc