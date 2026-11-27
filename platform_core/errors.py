"""Stable API error envelope shared by the web API, gateway, and workers.

This module is a public contract: the React admin console and the DeepSeek
Harness plugin both parse the JSON produced by :func:`error_body` and read the
``x-platform-request-id`` header. Every response sets :data:`REQUEST_ID_HEADER`,
and every error body repeats the same value under ``error.request_id`` so a
failed call can be correlated with server logs.

Messages are rendered directly to end users. Never put secrets, tokens,
credentials, or internal stack traces in an :class:`ApiError` message.

The module is deliberately framework-free: no FastAPI, no handlers, and no
logging, so gateways and workers can import it without pulling in the web
stack.
"""

from __future__ import annotations

import re
from typing import Any

#: Single source of truth for the request correlation header. Every response
#: sets this header, and :func:`error_body` embeds the same value in the body.
REQUEST_ID_HEADER = "x-platform-request-id"

_HTTP_STATUS_MIN = 100
_HTTP_STATUS_MAX = 599

_CODE_RE = re.compile(r"[a-z0-9_]+")


class ApiError(Exception):
    """An error that maps to a stable machine-readable code and HTTP status.

    ``code`` is a stable identifier that clients may map or localize. When
    ``message`` is omitted it falls back to ``code``, so that fallback is a
    machine-readable value rather than a ready-made user-facing sentence.
    A provided ``message`` is rendered directly to users, so it must never
    contain secrets.

    ``detail`` is optional structured context (a small JSON object) carried
    alongside ``code``/``message`` for clients that need to render a precise
    explanation -- for example the per-table reference counts behind a
    ``409 user_in_use``. It is emitted only when provided, so the envelope
    keeps its historical shape for every error that does not set it.
    """

    status_code: int
    code: str
    message: str

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        if isinstance(status_code, bool) or not isinstance(status_code, int):
            raise TypeError(
                "status_code must be an int, "
                f"got {status_code!r} of type {type(status_code).__name__}"
            )
        if not _HTTP_STATUS_MIN <= status_code <= _HTTP_STATUS_MAX:
            raise ValueError(
                f"status_code must be within {_HTTP_STATUS_MIN}-{_HTTP_STATUS_MAX}, "
                f"got {status_code!r}"
            )
        if not _CODE_RE.fullmatch(code):
            raise ValueError(f"code must be non-empty and match [a-z0-9_]+, got {code!r}")
        if message is not None:
            if not isinstance(message, str):
                raise TypeError(
                    f"message must be a str, got {message!r} of type {type(message).__name__}"
                )
            if not message:
                raise ValueError("message must be non-empty when provided")
        if detail is not None and not isinstance(detail, dict):
            raise TypeError(
                f"detail must be a dict, got {detail!r} of type {type(detail).__name__}"
            )

        self.status_code = status_code
        self.code = code
        self.message = message if message is not None else code
        self.detail = detail
        # Keep the constructor arguments in ``args`` so ``pickle`` and
        # ``copy.deepcopy`` can rebuild the exception with its original state
        # (including a structured detail).
        super().__init__(status_code, code, self.message, detail)

    def __str__(self) -> str:
        return self.message

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(status_code={self.status_code!r}, "
            f"code={self.code!r}, message={self.message!r})"
        )


def error_body(err: ApiError, request_id: str) -> dict[str, Any]:
    """Return the public error envelope for ``err``.

    A fresh dict is built on every call so callers can freely mutate the
    result. ``request_id`` must be a ``str`` and must be the value also sent
    in :data:`REQUEST_ID_HEADER`. An empty string is the intentional
    "no id available" sentinel emitted by the planned handler via
    ``request.headers.get(REQUEST_ID_HEADER, "")``.
    """
    if not isinstance(request_id, str):
        raise TypeError(
            f"request_id must be a str, got {request_id!r} of type {type(request_id).__name__}"
        )
    error: dict[str, Any] = {
        "code": err.code,
        "message": err.message,
        "request_id": request_id,
    }
    if err.detail is not None:
        error["detail"] = err.detail
    return {"error": error}
