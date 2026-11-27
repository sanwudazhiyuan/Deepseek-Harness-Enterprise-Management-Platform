"""Idempotent conversation ingest for plugin batches (spec §10.4, §11.1).

A batch is a session's events in order. Three properties matter:

* **Idempotent.** The plugin retries after a failure, so the same
  ``(conversation, seq)`` may arrive twice. A duplicate is counted and
  skipped, never written twice. Each insert runs in its own savepoint, so a
  duplicate that slips past the pre-check (two batches in flight) rolls back
  only that event instead of the batch.
* **Redacted on the way in.** The plugin redacts with the policy it last saw,
  which may be stale; the project's current patterns are applied again here.
  Redaction is idempotent for the ``***`` replacement.
* **Bounded.** An envelope is size-capped and event-capped before any parsing
  work happens.

Only events the platform can use are stored; unknown types are kept as-is
because the plugin already dropped the ones it does not recognize, and a
stored event is cheaper than a silently missing hole in a timeline.
"""

from __future__ import annotations

import gzip
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Conversation, ConversationEvent, Instance, Project
from platform_core.timeutil import utcnow

#: Largest decoded envelope accepted. The plugin caps batches well below this;
#: the limit is here so a misbehaving client cannot force a large allocation.
MAX_ENVELOPE_BYTES = 2 * 1024 * 1024
#: Largest number of events in one envelope.
MAX_EVENTS = 500
#: Longest title kept from the first user message.
TITLE_LIMIT = 120

SUPPORTED_SCHEMA = 1


@dataclass
class IngestResult:
    accepted: int = 0
    duplicates: int = 0


def _compile(patterns: list[str]) -> list[re.Pattern[str]]:
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error:
            # An administrator-supplied pattern that does not compile must not
            # stop ingest; the rest still apply.
            continue
    return compiled


def _redact(value: Any, patterns: list[re.Pattern[str]]) -> Any:
    if isinstance(value, str):
        for regex in patterns:
            value = regex.sub("***", value)
        return value
    if isinstance(value, list):
        return [_redact(item, patterns) for item in value]
    if isinstance(value, dict):
        return {key: _redact(item, patterns) for key, item in value.items()}
    return value


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _usage_tokens(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0

    def as_int(*keys: str) -> int:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, (int, float)) and value > 0:
                return int(value)
        return 0

    return as_int("inputTokens", "input_tokens") + as_int("outputTokens", "output_tokens")


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # A naive timestamp has no defined instant; treat it as unusable
        # rather than guessing a zone.
        return None
    return parsed


def decode_envelope(raw: bytes, content_encoding: str) -> dict[str, Any]:
    """Decompress, size-check, and parse an ingest envelope."""

    if content_encoding.lower() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError) as exc:
            raise ValueError("body is not valid gzip") from exc
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise ValueError("batch exceeds 2 MiB")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("body is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("envelope must be a JSON object")
    return payload


class IngestService:
    def __init__(self, db: AsyncSession, instance: Instance) -> None:
        self._db = db
        self._instance = instance

    async def ingest(self, envelope: dict[str, Any]) -> IngestResult:
        if envelope.get("schema_version") != SUPPORTED_SCHEMA:
            raise ValueError("unsupported schema_version")
        session_id = envelope.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id is required")
        events = envelope.get("events")
        if not isinstance(events, list):
            raise ValueError("events must be a list")
        if len(events) > MAX_EVENTS:
            raise ValueError(f"events must contain at most {MAX_EVENTS} entries")

        project = await self._db.get(Project, self._instance.project_id)
        patterns = _compile(project.redaction_patterns if project is not None else [])

        conversation = await self._db.scalar(
            select(Conversation).where(
                Conversation.instance_id == self._instance.id,
                Conversation.dsh_session_id == session_id,
            )
        )
        created = conversation is None
        if conversation is None:
            conversation = Conversation(
                project_id=self._instance.project_id,
                user_id=self._instance.user_id,
                instance_id=self._instance.id,
                dsh_session_id=session_id,
                last_event_at=utcnow(),
            )
            self._db.add(conversation)
            await self._db.flush()

        result = IngestResult()
        latest_ts: datetime | None = None
        for raw in events:
            if not isinstance(raw, dict):
                continue
            seq = raw.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                continue
            exists = await self._db.scalar(
                select(ConversationEvent.id).where(
                    ConversationEvent.conversation_id == conversation.id,
                    ConversationEvent.seq == seq,
                )
            )
            if exists is not None:
                result.duplicates += 1
                continue

            event_type = str(raw.get("type") or "")
            data = _redact(raw.get("data"), patterns)
            role = None
            tool_name = None
            if event_type == "user/message":
                role = "user"
            elif event_type == "assistant/message":
                role = "assistant"
            elif event_type == "tool/call" and isinstance(data, dict):
                tool_name = str(data.get("name") or "") or None

            event_ts = _parse_ts(raw.get("ts"))
            try:
                async with self._db.begin_nested():
                    self._db.add(
                        ConversationEvent(
                            conversation_id=conversation.id,
                            seq=seq,
                            event_type=event_type,
                            role=role,
                            # The column is JSONB; a scalar payload is wrapped
                            # rather than dropped.
                            content=data if isinstance(data, dict) else {"value": data},
                            tool_name=tool_name,
                            event_ts=event_ts,
                        )
                    )
            except IntegrityError:
                # Lost a race with a concurrent batch carrying the same seq.
                result.duplicates += 1
                continue

            if role is not None:
                conversation.message_count += 1
            if event_type == "assistant/message" and isinstance(data, dict):
                conversation.token_total += _usage_tokens(data.get("usage"))
            if not conversation.title and event_type == "user/message":
                text = _extract_text(
                    (data or {}).get("content") if isinstance(data, dict) else None
                ).strip()
                if text:
                    conversation.title = text[:TITLE_LIMIT]
            if event_ts is not None and (latest_ts is None or event_ts > latest_ts):
                latest_ts = event_ts
            result.accepted += 1

        # A conversation created by a backfill must report its newest event,
        # not the moment the backfill arrived; an existing one only moves
        # forward, so a late duplicate of an old event cannot rewind it.
        if latest_ts is not None and (created or latest_ts > conversation.last_event_at):
            conversation.last_event_at = latest_ts

        await self._db.flush()
        return result
