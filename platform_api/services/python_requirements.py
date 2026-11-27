"""Validation and normalisation of pip requirements text.

The platform writes requirements into a pip requirements file that is mounted
read-only into every instance of a project (project manual pins plus the pins
of enabled skills).  That file is consumed by ``pip install --no-index``, so
the accepted syntax is deliberately narrow: one distribution pin per line,
nothing that pip would interpret as an option, a URL, or a conditional.

Two modes are supported:

* **Strict** (the default) is the only mode used for anything that gets
  stored or written to disk: project manual requirements, offline skill input,
  and the persisted ``skill.requirements``.  Every entry must be a pinned
  ``name==version`` (optionally ``name[extra]==version``).  URLs, ``-e``,
  index flags, ``-r``/``-c``, environment markers, ranges, ``*`` wildcards
  (``==1.*`` is a range, not a pin: it breaks the entrypoint's skip-marker
  assumption and can never match a wheel) and any line starting with ``-``
  are rejected.
* **``allow_ranges=True``** exists solely for the online skill-upload input,
  before the pins are resolved by the resolver.  It also accepts bare names
  and PEP 440 specifier sets (``>=``, ``<=``, ``~=``, ``!=``, ``>``, ``<``,
  ``==``, ``===`` and comma-separated sets) but still rejects URLs, options,
  environment markers, and whitespace inside a specifier set.  The strict
  path is never loosened.

Because the input is a pip-format file, full-line comments (``# ...``) and
inline comments (a ``#`` preceded by whitespace) are stripped while
normalising, exactly as pip does.  Every remaining non-empty line is
trimmed and validated; the function returns one entry per line joined by
``\\n`` (no trailing newline).  Empty or comment-only input normalises to
``""``, meaning "no requirements".

Names are matched with PEP 503-style syntax (``[A-Za-z0-9]`` followed by
``[A-Za-z0-9._-]`` with an alphanumeric last character), but their casing is
preserved here.  PEP 503 normalisation is a separate concern applied by
callers that compare packages.

Any rejected line raises :class:`ValueError` naming the normalised
(comment-stripped and trimmed) line; the message is shown (redacted) in UI
errors.
"""

from __future__ import annotations

import re

# PEP 503-style distribution name, casing preserved.
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_EXTRAS = rf"\[{_NAME}(?:,{_NAME})*\]"

# A version token follows the version-spec charset: digits, letters for
# pre/post releases, ``!`` for PEP 440 epochs (``1!2.0``), ``+`` for local
# versions (``1.0+local``), ``*`` for wildcards (range mode only), and
# ``.``/``-``/``_`` separators.  Whitespace, line continuations (``\``),
# markers, comments, null bytes, quotes, and ``@`` are deliberately excluded
# so validated text round-trips into a pip requirements file unchanged.
_VERSION = r"[A-Za-z0-9!+._*-]+"
# Strict pins exclude ``*``: a wildcard is not an exact pin.
_PIN_VERSION = r"[A-Za-z0-9!+._-]+"

_PINNED = re.compile(rf"{_NAME}(?:{_EXTRAS})?=={_PIN_VERSION}")
_SPECIFIER = rf"(?:===|==|~=|!=|>=|<=|>|<){_VERSION}"
_SPECIFIER_SET = rf"{_SPECIFIER}(?:,{_SPECIFIER})*"
_RANGED = re.compile(rf"{_NAME}(?:{_EXTRAS})?(?:{_SPECIFIER_SET})?")

# A ``#`` starts a comment at the beginning of a line or after whitespace.
_COMMENT = re.compile(r"(?:^|\s+)#.*$")


def _strip_comment(line: str) -> str:
    return _COMMENT.sub("", line).strip()


def validate_requirements(text: str, *, allow_ranges: bool = False) -> str:
    """Return normalised requirements text, or raise ``ValueError``.

    ``allow_ranges`` is used only for online skill-upload input before pins
    are resolved; see the module docstring.  The error message names the
    normalised (comment-stripped and trimmed) offending line.
    """
    pattern = _RANGED if allow_ranges else _PINNED
    entries: list[str] = []
    for raw_line in text.splitlines():
        entry = _strip_comment(raw_line)
        if not entry:
            continue
        if entry.startswith("-") or not pattern.fullmatch(entry):
            raise ValueError(f"invalid requirement line: {entry!r}")
        entries.append(entry)
    return "\n".join(entries)
