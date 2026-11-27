"""Instance authentication for the platform API's internal listener.

The implementation is shared with the gateway's lease listener so both halves
of the system agree on what a valid instance is; see
:mod:`platform_core.instance_auth`. This module exists so the API's call sites
have a service-layer import path like every other service here.
"""

from __future__ import annotations

from platform_core.instance_auth import KEY_PREFIX_LENGTH, authenticate_instance

__all__ = ["KEY_PREFIX_LENGTH", "authenticate_instance"]
