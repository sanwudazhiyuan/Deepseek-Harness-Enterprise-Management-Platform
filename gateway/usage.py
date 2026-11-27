"""Token-usage parsing for the model gateway's two upstream protocols.

Both parsers accept raw response bytes: SSE streams for ``stream=true`` and a
single JSON body otherwise. Chunks may split an SSE event at any byte; the
internal buffer holds partial lines until a newline arrives, and ``finish``
consumes whatever trailing bytes remain.

Anthropic reports input/cache tokens in ``message_start.message.usage`` and
output tokens in ``message_delta.usage``; the non-streaming body carries a
top-level ``usage``. OpenAI reports ``usage`` on the final SSE chunk (when
``stream_options.include_usage`` is set) or at the top level of a
non-streaming body. A stream that ends without any usage payload stays
``complete=False`` so metering records it as incomplete and never charges
quota for it.

Only token counters are extracted here; prompt and response content is never
retained, logged, or persisted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass


@dataclass
class Usage:
    """Token counters for one request; cache counters are kept separate."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


class _Parser:
    def __init__(self) -> None:
        self._buffer = b""
        self._complete = False
        self._usage = Usage()

    @property
    def input_tokens(self) -> int:
        return self._usage.input_tokens

    @property
    def output_tokens(self) -> int:
        return self._usage.output_tokens

    @property
    def cache_read_tokens(self) -> int:
        return self._usage.cache_read_tokens

    @property
    def cache_write_tokens(self) -> int:
        return self._usage.cache_write_tokens

    @property
    def complete(self) -> bool:
        return self._complete

    def feed(self, chunk: bytes) -> None:
        """Buffer ``chunk`` and consume every line it completes.

        One-pass split: the trailing partial line (possibly empty) stays in
        the buffer, so events split across arbitrary chunk boundaries are
        reassembled without re-scanning and copying the buffer per line.
        """
        self._buffer += chunk
        lines = self._buffer.split(b"\n")
        self._buffer = lines.pop()
        for line in lines:
            self._consume(line)

    def _consume(self, line: bytes) -> None:
        raise NotImplementedError

    def finish(self) -> None:
        if self._buffer.strip():
            self._consume(self._buffer)
        self._buffer = b""


class AnthropicUsageParser(_Parser):
    def _consume(self, line: bytes) -> None:
        text = line.decode("utf-8", errors="replace").strip()
        if text.startswith("data:"):
            text = text[5:].strip()
        if not text or text == "[DONE]":
            return
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            message = payload.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            return
        self._usage.input_tokens = max(
            self._usage.input_tokens, int(usage.get("input_tokens", 0) or 0)
        )
        outputs = int(usage.get("output_tokens", 0) or 0)
        if outputs:
            self._usage.output_tokens = outputs
        self._usage.cache_read_tokens = max(
            self._usage.cache_read_tokens, int(usage.get("cache_read_input_tokens", 0) or 0)
        )
        self._usage.cache_write_tokens = max(
            self._usage.cache_write_tokens,
            int(usage.get("cache_creation_input_tokens", 0) or 0),
        )
        if self._usage.input_tokens or self._usage.output_tokens:
            self._complete = True


class OpenAIUsageParser(_Parser):
    def _consume(self, line: bytes) -> None:
        text = line.decode("utf-8", errors="replace").strip()
        if text.startswith("data:"):
            text = text[5:].strip()
        if not text or text == "[DONE]":
            return
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        usage = payload.get("usage")
        if not isinstance(usage, dict) or not usage:
            return
        # Some OpenAI-compatible proxies emit trailing empty or all-zero
        # usage chunks after the real one. A zero must never erase an
        # observed count: that would record a fully consumed request as
        # incomplete and silently drop its quota charge. Keep the previous
        # value whenever a field reports zero, mirroring the Anthropic
        # parser's non-zero guards.
        prompt = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
        if prompt:
            self._usage.input_tokens = prompt
        completion = int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0)
        if completion:
            self._usage.output_tokens = completion
        # OpenAI-compatible servers (SGLang among them) send
        # "prompt_tokens_details": null when there is no detail object; that
        # is an absent detail, not malformed usage, and must not cost the
        # request its charge.
        details = usage.get("prompt_tokens_details")
        cached = int(details.get("cached_tokens", 0) or 0) if isinstance(details, dict) else 0
        if cached:
            self._usage.cache_read_tokens = cached
        if self._usage.input_tokens or self._usage.output_tokens:
            self._complete = True
