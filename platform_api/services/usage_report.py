"""Admin usage report: totals, time buckets, and a breakdown over one filter set.

One grouped query feeds all three views, so the KPI tiles, the chart and the
table are always the same snapshot. Buckets and day boundaries are computed in
``Asia/Shanghai``: the dashboard has one report timezone, unlike project
quotas, which keep their own.

The bucket label expression is dialect-specific because the API test suite runs
on SQLite (no ``date_trunc``/``AT TIME ZONE``). Production is PostgreSQL and
uses ``to_char(date_trunc(...), timezone('Asia/Shanghai', created_at))``; the
SQLite branch shifts by the fixed +08:00 offset with ``strftime``. Both return
identical label strings, and everything after the expression is shared. An
integration test exercises the PostgreSQL branch against a real server.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import ModelRoute, Project, UsageRecord

REPORT_TIMEZONE = ZoneInfo("Asia/Shanghai")
REPORT_TIMEZONE_NAME = "Asia/Shanghai"
MAX_RANGE_DAYS = 366

GroupBy = Literal["model", "project"]

#: Format strings: PostgreSQL ``to_char`` on the left, Python/SQLite on the
#: right. Kept adjacent so the two never drift.
_PG_FORMAT = {"day": "YYYY-MM-DD", "hour": "YYYY-MM-DD HH24:00"}
_PY_FORMAT = {"day": "%Y-%m-%d", "hour": "%Y-%m-%d %H:00"}


class UsageReportError(ValueError):
    """Invalid filter input; the caller maps it to a 400."""


def bucket_kind(start: date, end: date) -> Literal["day", "hour"]:
    """Hour buckets for a range of at most two calendar days, else day."""
    return "hour" if (end - start).days <= 1 else "day"


def _bucket_label_expr(dialect: str, kind: Literal["day", "hour"]) -> ColumnElement[str]:
    """SQL expression producing the local bucket label for a row.

    The two branches are the only dialect-dependent lines in this module.
    """
    if dialect == "postgresql":
        local = func.timezone(REPORT_TIMEZONE_NAME, UsageRecord.created_at)
        return func.to_char(func.date_trunc(kind, local), _PG_FORMAT[kind])
    # SQLite (tests): datetimes are stored as UTC ISO strings; Asia/Shanghai
    # has been a fixed +08:00 offset since 1991, so the modifier is exact.
    return func.strftime(_PY_FORMAT[kind], UsageRecord.created_at, "+8 hours")


def _dense_buckets(start: date, end: date, kind: Literal["day", "hour"]) -> list[str]:
    """Every bucket label in the range, including empty ones, in order."""
    cursor = datetime.combine(start, time.min, tzinfo=REPORT_TIMEZONE)
    stop = datetime.combine(end + timedelta(days=1), time.min, tzinfo=REPORT_TIMEZONE)
    step = timedelta(hours=1) if kind == "hour" else timedelta(days=1)
    labels: list[str] = []
    while cursor < stop:
        labels.append(cursor.strftime(_PY_FORMAT[kind]))
        cursor += step
    return labels


def _utc_range(start: date, end: date) -> tuple[datetime, datetime]:
    """Half-open UTC instant range covering the local calendar days."""
    local_start = datetime.combine(start, time.min, tzinfo=REPORT_TIMEZONE)
    local_end = datetime.combine(end + timedelta(days=1), time.min, tzinfo=REPORT_TIMEZONE)
    return local_start.astimezone(UTC), local_end.astimezone(UTC)


def _validate_range(start: date, end: date) -> None:
    if end < start:
        raise UsageReportError("'to' must not be earlier than 'from'")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise UsageReportError(f"the range must not exceed {MAX_RANGE_DAYS} days")


async def _resolve_filters(
    db: AsyncSession,
    project_ids: Sequence[uuid.UUID],
    model_keys: Sequence[str],
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """Validate the id/key filters and return the ids actually applied.

    Unknown values are a 400, not an empty result: a silent empty dashboard
    hides a typo in a shared link.
    """
    resolved_projects = list(dict.fromkeys(project_ids))
    if resolved_projects:
        known = set(
            (
                await db.execute(select(Project.id).where(Project.id.in_(resolved_projects)))
            )
            .scalars()
            .all()
        )
        missing = [str(value) for value in resolved_projects if value not in known]
        if missing:
            raise UsageReportError(f"unknown project_id: {', '.join(missing)}")

    resolved_models: list[uuid.UUID] = []
    keys = list(dict.fromkeys(key for key in model_keys if key))
    if keys:
        rows = (
            await db.execute(
                select(ModelRoute.id, ModelRoute.key).where(ModelRoute.key.in_(keys))
            )
        ).all()
        by_key = {str(row.key): row.id for row in rows}
        missing_keys = [key for key in keys if key not in by_key]
        if missing_keys:
            raise UsageReportError(f"unknown model_key: {', '.join(missing_keys)}")
        resolved_models = [by_key[key] for key in keys]
    return resolved_projects, resolved_models


async def _group_names(
    db: AsyncSession, group_by: GroupBy, group_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, str, str]]:
    """``id -> (filter token, human key, display name)`` for the groups present.

    The token is what a client sends back as ``model_key`` / ``project_id``:
    the route key for model grouping, the project uuid for project grouping.
    """
    if not group_ids:
        return {}
    if group_by == "model":
        rows = (
            await db.execute(
                select(ModelRoute.id, ModelRoute.key, ModelRoute.display_name).where(
                    ModelRoute.id.in_(group_ids)
                )
            )
        ).all()
        return {row.id: (row.key, row.key, row.display_name) for row in rows}
    rows = (
        await db.execute(
            select(Project.id, Project.key, Project.name).where(Project.id.in_(group_ids))
        )
    ).all()
    return {row.id: (str(row.id), row.key, row.name) for row in rows}


def _round(value: float, digits: int) -> float:
    return float(round(value, digits))


async def build_usage_report(
    db: AsyncSession,
    *,
    start: date,
    end: date,
    project_ids: Sequence[uuid.UUID] = (),
    model_keys: Sequence[str] = (),
    group_by: GroupBy = "model",
) -> dict[str, Any]:
    """Assemble the report payload for one filter set."""
    _validate_range(start, end)
    projects, model_ids = await _resolve_filters(db, project_ids, model_keys)

    kind = bucket_kind(start, end)
    bucket_label = _bucket_label_expr(db.get_bind().dialect.name, kind)
    group_column = UsageRecord.model_route_id if group_by == "model" else UsageRecord.project_id

    start_utc, end_utc = _utc_range(start, end)
    statement = (
        select(
            bucket_label.label("bucket"),
            group_column.label("group_id"),
            func.count().label("calls"),
            func.count().filter(UsageRecord.status == "ok").label("ok_calls"),
            func.sum(UsageRecord.quota_tokens).label("quota_tokens"),
            func.sum(UsageRecord.input_tokens).label("input_tokens"),
            func.sum(UsageRecord.output_tokens).label("output_tokens"),
            func.sum(UsageRecord.cache_read_tokens).label("cache_read_tokens"),
            func.sum(UsageRecord.cache_write_tokens).label("cache_write_tokens"),
        )
        .where(UsageRecord.created_at >= start_utc, UsageRecord.created_at < end_utc)
        .group_by(bucket_label, group_column)
    )
    if projects:
        statement = statement.where(UsageRecord.project_id.in_(projects))
    if model_ids:
        statement = statement.where(UsageRecord.model_route_id.in_(model_ids))
    result = (await db.execute(statement)).all()

    grouped: dict[uuid.UUID, dict[str, Any]] = {}
    totals: dict[str, float] = {
        "calls": 0,
        "ok_calls": 0,
        "failures": 0,
        "quota_tokens": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    for row in result:
        calls = int(row.calls or 0)
        ok_calls = int(row.ok_calls or 0)
        entry = grouped.setdefault(
            row.group_id,
            {
                "calls": 0,
                "ok_calls": 0,
                "quota_tokens": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "by_bucket": {},
            },
        )
        quota = int(row.quota_tokens or 0)
        entry["calls"] += calls
        entry["ok_calls"] += ok_calls
        entry["quota_tokens"] += quota
        entry["input_tokens"] += int(row.input_tokens or 0)
        entry["output_tokens"] += int(row.output_tokens or 0)
        entry["cache_read_tokens"] += int(row.cache_read_tokens or 0)
        entry["cache_write_tokens"] += int(row.cache_write_tokens or 0)
        entry["by_bucket"][row.bucket] = {
            "calls": calls,
            "quota_tokens": quota,
        }
        totals["calls"] += calls
        totals["ok_calls"] += ok_calls
        for key in (
            "quota_tokens",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
        ):
            totals[key] += int(getattr(row, key) or 0)

    totals["failures"] = totals["calls"] - totals["ok_calls"]
    totals["avg_quota_tokens"] = (
        _round(totals["quota_tokens"] / totals["ok_calls"], 1) if totals["ok_calls"] else 0.0
    )

    names = await _group_names(db, group_by, list(grouped))
    buckets = _dense_buckets(start, end, kind)
    total_tokens = totals["quota_tokens"]

    series: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for group_id, entry in grouped.items():
        fallback = str(group_id)
        key, label, name = names.get(group_id, (fallback, fallback, fallback))
        series.append(
            {
                "key": key,
                "label": label,
                "name": name,
                "calls": [entry["by_bucket"].get(bucket, {}).get("calls", 0) for bucket in buckets],
                "quota_tokens": [
                    entry["by_bucket"].get(bucket, {}).get("quota_tokens", 0)
                    for bucket in buckets
                ],
            }
        )
        rows.append(
            {
                "key": key,
                "label": label,
                "name": name,
                "calls": entry["calls"],
                "ok_calls": entry["ok_calls"],
                "failures": entry["calls"] - entry["ok_calls"],
                "quota_tokens": entry["quota_tokens"],
                "input_tokens": entry["input_tokens"],
                "output_tokens": entry["output_tokens"],
                "share": _round(entry["quota_tokens"] / total_tokens, 4) if total_tokens else 0.0,
            }
        )
    series.sort(key=lambda item: (-sum(item["calls"]), item["label"]))
    rows.sort(key=lambda item: (-int(item["calls"]), str(item["label"])))

    return {
        "meta": {
            "from": start.isoformat(),
            "to": end.isoformat(),
            "bucket": kind,
            "timezone": REPORT_TIMEZONE_NAME,
            "group_by": group_by,
        },
        "totals": totals,
        "buckets": buckets,
        "series": series,
        "rows": rows,
    }