"""RFC 9562 UUID version 7 generation.

Layout of the 128 bits, most significant first:

- 48 bits: Unix timestamp in milliseconds
- 4 bits: version (``7``)
- 12 bits: ``rand_a``
- 2 bits: variant (``10``)
- 62 bits: ``rand_b``

The 74 bits outside the timestamp, version, and variant fields are random.
Because those bits are not a counter, ids generated within the same
millisecond do not sort in creation order; callers that need strict ordering
must not treat UUIDv7 lexical order as a sequence.

The 48-bit millisecond field is masked, so it wraps around roughly in the
year 10889. A backward wall-clock step also makes later generations sort
before earlier ones, because the field follows the clock rather than a
monotonic source.
"""

from __future__ import annotations

import os
import time
import uuid

_TIMESTAMP_MASK = (1 << 48) - 1
_RAND_A_MASK = 0x0FFF
_RAND_B_MASK = (1 << 62) - 1


def uuid7() -> uuid.UUID:
    """Return a random RFC 9562 UUIDv7."""
    millis = int(time.time() * 1000) & _TIMESTAMP_MASK
    rand_a = int.from_bytes(os.urandom(2), "big") & _RAND_A_MASK
    rand_b = int.from_bytes(os.urandom(8), "big") & _RAND_B_MASK
    value = (millis << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return uuid.UUID(int=value)
