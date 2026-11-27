"""Authentication for the gateway's internal lease listener (spec §10.5).

Two callers reach this listener, and they are authenticated differently:

* **Instances** present their bearer and sign the body with the per-instance
  HMAC secret. That check is shared with the platform API's internal
  listener — see :mod:`platform_core.instance_auth` — so both services agree
  on what a valid instance is.
* **The platform API** (admin lease expiry, queue state) presents the shared
  deployment secret in ``X-Platform-Service-Token``. It is compared in
  constant time, and an unset secret never authorizes anyone.
"""

from __future__ import annotations

import hmac

from platform_core.errors import ApiError
from platform_core.instance_auth import KEY_PREFIX_LENGTH, authenticate_instance

__all__ = ["KEY_PREFIX_LENGTH", "authenticate_instance", "require_service_token"]


def require_service_token(expected: str, presented: str) -> None:
    """Authorize the platform API's shared service token.

    An empty configured token disables these routes rather than authorizing
    every caller with an empty header.
    """

    if not expected or not presented:
        raise ApiError(401, "service_token_invalid")
    if not hmac.compare_digest(expected, presented):
        raise ApiError(401, "service_token_invalid")
