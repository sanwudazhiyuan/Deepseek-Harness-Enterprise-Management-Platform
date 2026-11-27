"""Byte plumbing for the gateway: capped IO, usage-safe parsing, relays.

Responsibilities split out of the model app so the request path stays a
router and M3b's queue/lease logic can wrap admission around
:class:`StreamSession` without touching the relay itself:

- :func:`read_limited` / :func:`read_capped` bound request and non-stream
  response buffering, aborting the moment the cap is exceeded;
- :class:`MeteredParser` makes usage parsing failure-proof (spec 8.7);
- :class:`GuardedStreamResponse` and :class:`StreamSession` guarantee that
  upstream close, metering, and admission release run on every exit path —
  normal completion, mid-stream failure, total timeout, client disconnect,
  or a relay that never started — in normal control flow, never dependent
  on generator finalization by the garbage collector.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Protocol

import httpx
from anyio import CancelScope
from fastapi import Request
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from gateway.admission import AdmissionHandle
from gateway.auth import KeyContext
from gateway.usage import AnthropicUsageParser, OpenAIUsageParser, Usage
from platform_core.errors import REQUEST_ID_HEADER, ApiError
from platform_core.models import ModelRoute

logger = logging.getLogger("gateway.streaming")

#: Request bodies are read incrementally for model selection; 32 MiB covers
#: image offload while bounding memory. Non-stream upstream responses use the
#: same cap so a runaway upstream cannot exhaust the process either.
BODY_LIMIT = 32 * 1024 * 1024
RESPONSE_LIMIT = 32 * 1024 * 1024


async def read_limited(request: Request, limit: int = BODY_LIMIT) -> bytes:
    """Read the body incrementally, aborting the moment the limit is exceeded.

    Runs before authentication, so it must not buffer an unbounded chunked
    upload: the running total is checked per chunk and the stream is abandoned
    on overflow (the declared-length pre-check is only a fast path).
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
        except ValueError as exc:
            raise ApiError(400, "invalid_request_error", "invalid content-length") from exc
        if length > limit:
            raise ApiError(413, "request_too_large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise ApiError(413, "request_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


class ResponseTooLarge(Exception):
    """Internal signal: the non-stream upstream body exceeded the cap."""


async def read_capped(upstream: httpx.Response, limit: int = RESPONSE_LIMIT) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in upstream.aiter_raw():
        total += len(chunk)
        if total > limit:
            raise ResponseTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def upstream_response_headers(
    upstream: httpx.Response, request_id: str, default_content_type: str
) -> dict[str, str]:
    """Project the upstream headers worth reflecting to the client.

    Backoff signals (``Retry-After`` and the rate-limit families) must reach
    the client or it cannot back off correctly; everything else upstream
    sends is transport framing the gateway manages itself.
    """
    headers = {
        "content-type": upstream.headers.get("content-type", default_content_type),
        REQUEST_ID_HEADER: request_id,
    }
    for name, value in upstream.headers.items():
        lowered = name.lower()
        if lowered == "retry-after" or lowered.startswith(("x-ratelimit-", "anthropic-ratelimit-")):
            headers[name] = value
    return headers


class MeteredParser:
    """Usage parsing that can never break the response (spec 8.7).

    The parsers raise on malformed upstream usage fields (bad integers,
    null detail objects, wrong types). Any such failure is logged redacted
    and the request is recorded with zeroed counters, which metering stores
    as ``usage_complete=false`` and never charges. The upstream bytes are
    forwarded unchanged regardless. Once broken, the parser is no longer fed.
    """

    def __init__(self, parser: AnthropicUsageParser | OpenAIUsageParser, request_id: str) -> None:
        self._parser = parser
        self._request_id = request_id
        self._failed = False

    def feed(self, chunk: bytes) -> None:
        if self._failed:
            return
        try:
            self._parser.feed(chunk)
        except Exception as exc:
            self._fail(exc)

    def finish(self) -> Usage:
        if not self._failed:
            try:
                self._parser.finish()
            except Exception as exc:
                self._fail(exc)
        if self._failed:
            return Usage()
        return Usage(
            input_tokens=self._parser.input_tokens,
            output_tokens=self._parser.output_tokens,
            cache_read_tokens=self._parser.cache_read_tokens,
            cache_write_tokens=self._parser.cache_write_tokens,
        )

    def _fail(self, exc: Exception) -> None:
        self._failed = True
        # Redacted: the server id and exception type only, never usage
        # values, exception text, key material, or response content.
        logger.warning(
            "usage parsing failed; recording incomplete usage request_id=%s error=%s",
            self._request_id,
            type(exc).__name__,
        )


class GuardedStreamResponse(StreamingResponse):
    """Streaming response whose cleanup always runs, on every exit path.

    A bare generator's ``finally`` never runs if the generator is never
    started (client disconnects between ``send()`` and the first iteration),
    and under ASGI spec >= 2.4 a disconnect raises out of ``__call__`` before
    any background task. This wrapper runs ``cleanup`` in its own ``finally``
    so the upstream stream, metering, and the admission handle are released
    promptly in normal control flow, independent of generator finalization.
    A gone client is not a server error: disconnect exceptions are swallowed.
    """

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        cleanup: Callable[[], Awaitable[None]],
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(content, status_code=status_code, headers=headers)
        self._cleanup = cleanup

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except (ClientDisconnect, OSError):
            # The client went away mid-response; cleanup still runs below.
            pass
        finally:
            await self._cleanup()


async def passthrough(
    upstream: httpx.Response, *, started: float, total_timeout: float, request_id: str
) -> AsyncIterator[bytes]:
    """Relay raw bytes (files API) with the same deadline and failure handling
    as the metered relay; close the upstream even on cancellation."""
    deadline = started + total_timeout
    chunks = upstream.aiter_raw().__aiter__()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("files upstream total timeout request_id=%s", request_id)
                break
            try:
                async with asyncio.timeout(remaining):
                    chunk = await chunks.__anext__()
            except StopAsyncIteration:
                break
            except TimeoutError:
                logger.warning("files upstream total timeout request_id=%s", request_id)
                break
            yield chunk
    except httpx.HTTPError:
        # Mid-stream upstream failure: bytes already sent cannot be recalled;
        # end the response instead of raising bare after headers went out.
        pass
    finally:
        if not upstream.is_closed:
            with CancelScope(shield=True):
                await upstream.aclose()


class FinalizeFunc(Protocol):
    """The model app's metering callback; keeps streaming free of DB imports."""

    async def __call__(
        self,
        context: KeyContext,
        route: ModelRoute,
        usage: Usage,
        *,
        request_id: str,
        session_id: str | None,
        status: str,
        http_status: int,
        first_token_ms: float | None,
        latency_ms: float | None,
    ) -> None: ...


class StreamSession:
    """One streaming response's lifecycle: relay, metering, cleanup.

    The relay checks the total deadline per upstream read, never across a
    yield, so expiry is normal control flow (break -> cleanup) rather than a
    cancellation of the consumer task: the usage row is written promptly
    with status ``error``, distinct from ``client_disconnected``. A client
    that stops reading holds the connection until it resumes (deadline
    enforced on the next read) or disconnects; the httpx idle timeout bounds
    upstream stalls.

    Cleanup is idempotent and shared between the relay's ``finally`` and the
    guarded response's fallback, so whichever exit path runs first owns it.
    M3b's queue/lease logic wraps admission around this session unchanged.
    """

    def __init__(
        self,
        upstream: httpx.Response,
        metered: MeteredParser,
        *,
        finalize: FinalizeFunc,
        handle: AdmissionHandle,
        context: KeyContext,
        route: ModelRoute,
        request_id: str,
        session_id: str | None,
        started: float,
        status: str,
        total_timeout: float,
    ) -> None:
        self._upstream = upstream
        self._metered = metered
        self._finalize = finalize
        self._handle = handle
        self._context = context
        self._route = route
        self._request_id = request_id
        self._session_id = session_id
        self._started = started
        self._stream_status = status
        self._total_timeout = total_timeout
        self._first_token: float | None = None
        self._cleanup_done = False

    async def _cleanup(self) -> None:
        if self._cleanup_done:
            return
        self._cleanup_done = True
        # Shield cleanup from the disconnect cancellation so metering still
        # runs while the surrounding task group is cancelling.
        with CancelScope(shield=True):
            await self._upstream.aclose()
            usage = self._metered.finish()
            await self._finalize(
                self._context,
                self._route,
                usage,
                request_id=self._request_id,
                session_id=self._session_id,
                status=self._stream_status,
                http_status=self._upstream.status_code,
                first_token_ms=self._first_token,
                latency_ms=(time.monotonic() - self._started) * 1000,
            )
            await self._handle.release()

    async def fallback(self) -> None:
        """Runs when the relay never started (disconnect between send() and
        first iteration) or was abandoned mid-stream: record the disconnect
        and release everything. No-op if the relay already cleaned up."""
        self._stream_status = "client_disconnected"
        await self._cleanup()

    async def relay(self) -> AsyncIterator[bytes]:
        deadline = self._started + self._total_timeout
        chunks = self._upstream.aiter_raw().__aiter__()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._stream_status = "error"
                    logger.warning("upstream total timeout request_id=%s", self._request_id)
                    break
                try:
                    async with asyncio.timeout(remaining):
                        chunk = await chunks.__anext__()
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    self._stream_status = "error"
                    logger.warning("upstream total timeout request_id=%s", self._request_id)
                    break
                if self._first_token is None:
                    self._first_token = (time.monotonic() - self._started) * 1000
                self._metered.feed(chunk)
                yield chunk
        except (asyncio.CancelledError, GeneratorExit):
            # Client disconnect: cancel the upstream, record what arrived.
            self._stream_status = "client_disconnected"
            raise
        except httpx.HTTPError:
            # Mid-stream upstream failure: bytes already sent cannot be
            # recalled; record the error and end the response.
            self._stream_status = "error"
        finally:
            await self._cleanup()
