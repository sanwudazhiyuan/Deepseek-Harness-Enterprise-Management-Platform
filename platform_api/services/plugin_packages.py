"""Fetch, validation, and storage of dsh plugin bundles (npm ``.tgz``).

Structural analogue of :mod:`platform_api.services.skill_packages`, with the
extra hazards tar carries: symlinks, hardlinks, devices/FIFOs, GNU sparse
members, absolute members, and PAX header overrides (``path``/``size``) are all
rejected or bounded. Every member must live under the npm ``package/`` prefix;
every remaining path component goes through
:func:`skills._require_plain_component`.

**Acquisition is asynchronous (spec §5.2).** The registration endpoints only
validate the request, insert a ``pending`` row at the source's first stage
(``fetch`` for a registry, ``extract`` for an upload; the upload request also
writes the raw ``.tgz`` to a per-request temp file -- those bytes exist nowhere
else -- and promotes it into place only after the row commits), audit
``plugin.register``/``plugin.upload``, and commit. :func:`acquire_plugin` is
the service the background acquisition task calls: fetch/receipt -> extract ->
validate -> store, writing every ``acquisition_stage`` / ``acquisition_log`` /
``acquisition_state`` / ``error_detail`` transition itself (bounded, redacted,
timestamped + stage-tagged lines, mirroring ``skill_deps``). It stops after
"bundle stored and validated", leaving the row ``pending`` at stage
``discover``. That is deliberate: only ``ready`` plugins may be enabled
(§5.1), and readiness is proven by the sandboxed compatibility probe, so the
pre-probe state must not be ``ready``. The probe then transitions the row to
``ready`` or ``error``. Acquisition failures are recorded on the row (and are
retryable), never surfaced as a request error after the 202.

**Entry guard and attempt fencing.** :func:`acquire_plugin` only runs for a row
whose ``acquisition_state`` is ``pending``/``error`` AND whose
``acquisition_stage`` is ``fetch``/``extract``/``error`` (``error`` is the
stage a failure records, so accepting it is what makes a failed row
retryable); ``discover`` (bundle validated, awaiting the probe) and ``ready``
are terminal for this service. Retry, sweep and watchdog decisions therefore
key on **stage**, not just state: a ``pending`` row at ``discover`` is not a
stalled fetch. Each attempt increments
``acquisition_attempts`` with an atomic SQL increment and stamps
``acquisition_started_at`` with a per-attempt token; every subsequent write is
a conditional UPDATE fenced on ``(pending, token)``. A write matching zero rows
means the attempt was superseded (a watchdog, a sweep, or a newer attempt owns
the row): it abandons without touching disk and never resurrects a finished
row. Acquisition stages operate on ``pending_version or version`` (decision C),
so an upgrade never deletes or re-stores the live serving version.

**Staging residue.** A tree is built under the per-package ``.staging/``
directory and renamed into place; each attempt reaps that directory and the
upload artifact temp directory before doing any work. A reaping failure fails
the attempt with a clear, redacted reason instead of being swallowed, so a
Windows file lock cannot turn into a permanent misleading "already stored".

**Integrity / trust root.** Registry tarballs MUST carry a ``sha512`` SRI
``dist.integrity``; a missing, unsupported, or mismatching integrity is a hard
failure (never an unverified download). Uploads are ``npm pack`` artifacts,
which carry no SRI, so the upload path accepts bytes without integrity -- all
extraction/manifest guards still apply.

The digest does NOT make the packument trustworthy. The origin that ultimately
serves the packument (after TLS; redirects are followed, so a permitted
cross-origin packument redirect would move that trust root) is the trust root:
it supplies the ``dist.tarball`` URL *and* the digest, so a hostile packument
can make both self-consistent. The sha512 check anchors the tarball bytes only
-- it cannot vouch for the package version the admin asked for. Restricting
packument redirects to same-origin or upgrade-only is not enforced in B2.

**Accepted risk.** ``registry_url`` (admin-supplied) and ``dist.tarball``
(registry-supplied) are server-side fetches with no SSRF allowlist: an admin
who can register a plugin can make platform-api request internal hosts.
Restricting the reachable origin space is out of scope for B2.

**Manifest gate.** ``package.json`` must declare a dsh plugin: a ``dsh``
mapping with a ``client`` mapping (``platform`` must be ``"web"`` and
``exports["./client"]`` must resolve to a bundled file, matching the verified
dsh client-loader contract) and/or a ``bundle`` mapping (``patch`` entries must
reference bundled files). ``bundle_entry`` (the host bundle the overlay points
at) resolves from ``exports["."]`` -> ``main`` -> ``lib/index.js`` and must be a
real file in the tree. A declared ``dependencies`` object is allowed: the spec
only forbids external ``node_modules`` (esbuild-bundled plugins keep their
dependency list). Self-containment is enforced by rejecting any
``node_modules`` member in the archive. A client-only plugin (``dsh.client``
declared, but no resolvable host bundle) is rejected with an explicit
"not supported yet" message: the overlay always inserts a host bundle entry.

**Token secrecy.** The registry token is sent as ``Authorization: Bearer`` on
the packument request, and on the tarball request ONLY when the tarball origin
matches the registry origin (a registry-controlled CDN host must not receive
the credential). Redirects are followed -- npmmirror 302s tarballs to its CDN
-- and httpx strips ``Authorization`` on cross-origin redirects. The sha512
check anchors the TARBALL bytes to the digest the packument supplied, but it
cannot vouch for the packument itself (see the trust-root note above). The
token is never placed in an exception message, log line, audit detail, or
view; URL userinfo is rejected on input and stripped from any displayed URL
(:func:`safe_registry_url`).

Storage mirrors the skill pattern: the extracted tree lives at
``<data_root>/plugins/<package_name>/<version>/`` (nested for scoped names).
The retained ORIGINAL artifact differs by source (decision A): an upload's
``.tgz`` is the only copy of those bytes, so the upload request writes it to a
per-request temp file and promotes it to the sibling ``<version>.tgz`` only
after the row commits; a registry tarball is re-fetchable and is NOT retained,
so a registry retry always re-downloads. That is a deliberate deviation from
spec §5.5's "the original artifact is retained ... so a retry can resume
without a re-download": the rationale only holds for uploads. Either way the
artifact stays outside the tree, so the tree checksum and the container mount
never include it. ``checksum`` reuses
:func:`skill_packages.skill_tree_checksum` (SHA-256 over the sorted extracted
tree, 64 hex) so identical content re-fetched or re-packed never flaps
``config_hash``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import shutil
import tarfile
import uuid
import zlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import CursorResult, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.services.audit import record
from platform_api.services.skill_deps import append_log, redact_line
from platform_api.services.skill_packages import (
    MAX_COMPONENT_LENGTH,
    MAX_PATH_LENGTH,
    skill_tree_checksum,
)
from platform_api.services.skills import _require_plain_component, validate_version
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.models import Plugin
from platform_core.models.catalog import PACKAGE_NAME_MAX_LENGTH
from platform_core.timeutil import utcnow

logger = logging.getLogger(__name__)

#: Compressed artifact cap (spec §5.2), enforced while streaming the download
#: and on the raw upload bytes -- never after buffering an unbounded body.
MAX_COMPRESSED_BYTES = 100 * 1024 * 1024
#: Uncompressed guards mirroring the skill package shape, scaled for the
#: larger compressed cap (a tgz can expand ~10x).
MAX_UNCOMPRESSED_BYTES = 400 * 1024 * 1024
MAX_ENTRY_BYTES = 100 * 1024 * 1024
MAX_ENTRIES = 5000
#: Bound on the DECOMPRESSED tar byte stream, not just the sum of member
#: payloads. ``tarfile`` reads PAX/GNU long-name/long-link extended-header
#: BODIES with a single unbounded ``read`` while parsing, before the member
#: loop can apply :data:`MAX_ENTRY_BYTES`/``MAX_UNCOMPRESSED_BYTES``; a small
#: compressed archive could therefore force a large allocation. The budget
#: reader in :func:`_open_plugin_tar` clamps every read to what remains of this
#: bound. It admits the full :data:`MAX_UNCOMPRESSED_BYTES` payload plus the
#: per-entry stream overhead that is NOT member payload: a tar body is padded
#: to a 512-byte block, and a PAX ``path`` record (``"<len> path=<value>\n"``)
#: has its own extended header plus a body padded to 512 bytes. The worst case
#: is a PAX header block + padded PAX body + real header block + the body
#: padding of the member itself; the length prefix of a ``MAX_PATH_LENGTH``
#: record needs at most 6 decimal digits. This keeps even
#: :data:`MAX_ENTRIES` max-length paths safely inside the bound (the earlier
#: ``512 + MAX_PATH_LENGTH`` allowance undercounted padded PAX bodies).
_PAX_PATH_RECORD_MAX_BYTES = 6 + 1 + len("path=") + MAX_PATH_LENGTH + 1
_PAX_PATH_BODY_PADDED_BYTES = ((_PAX_PATH_RECORD_MAX_BYTES + 511) // 512) * 512
_PER_ENTRY_STREAM_OVERHEAD = 3 * 512 + _PAX_PATH_BODY_PADDED_BYTES
MAX_TAR_STREAM_BYTES = (
    MAX_UNCOMPRESSED_BYTES + MAX_ENTRIES * _PER_ENTRY_STREAM_OVERHEAD + 1024 * 1024
)
#: Abbreviated packuments are metadata, but a hostile registry must not be able
#: to exhaust memory with an unbounded JSON body; stream it under this cap too.
MAX_PACKUMENT_BYTES = 10 * 1024 * 1024

PACKAGE_PREFIX = "package/"
MANIFEST_NAME = "package.json"
ARTIFACT_SUFFIX = ".tgz"
#: Per-package scratch directory for a tree being extracted; renamed into place
#: atomically. The next attempt reaps the whole directory, so a crash between
#: ``mkdir`` and ``os.replace`` cannot leak up to 400 MB per crash forever.
STAGING_DIRNAME = ".staging"
#: Per-package directory holding an upload's in-flight artifact bytes. Each
#: request owns a unique temp file and only ever removes its own; acquisition
#: reaps the directory at attempt start (no upload can be in flight for a
#: package that already has a row, because the upload endpoint rejects it).
ARTIFACT_TEMP_DIRNAME = ".uploads"
#: Container mount point for stored plugin bundles (spec §5.4).
#: ``storage_path`` is CONTAINER-visible (same rule as ``Skill.storage_path``);
#: the host tree lives at ``<data_root>/plugins/<package_name>/<version>/``.
CONTAINER_PLUGIN_ROOT = "/opt/dsh-plugins"
PLUGIN_ROOT_DIRNAME = "plugins"
PACKUMENT_ACCEPT = "application/vnd.npm.install-v1+json"
#: Explicit per-request timeout: the shared app client's default is too short
#: for a 100 MB tarball, and a registry must never hold a request open forever.
FETCH_TIMEOUT = httpx.Timeout(120.0, connect=10.0)

_READ_CHUNK = 1024 * 1024
_SHA512_BYTES = 64


class PluginPackageError(ValueError):
    """A plugin artifact failed validation (maps to 400 ``invalid_plugin_package``)."""


class PluginPackageTooLarge(PluginPackageError):
    """The compressed artifact exceeds the cap (maps to 413 ``plugin_too_large``)."""


class PluginFetchError(Exception):
    """The registry could not be reached or answered with an HTTP error.

    Maps to 502 ``plugin_fetch_failed``: an upstream failure, not a bad
    request. Content-level problems (bad packument shape, missing integrity,
    mismatch) are :class:`PluginPackageError` (400) instead.
    """


@dataclass(frozen=True)
class PluginBundleEntry:
    """One validated tar member, relative to the ``package/`` root."""

    #: Root-relative path, ``/``-separated, no trailing slash.
    path: str
    is_dir: bool
    executable: bool
    #: Original tar member name, used to stream the bytes back out at store time.
    archive_name: str


@dataclass(frozen=True)
class PluginBundle:
    """A validated plugin tgz, ready for :func:`store_plugin_bundle`.

    The original compressed bytes are kept only so storage can re-open the
    archive and stream members out in archive order; this module does NOT
    retain a registry tarball (decision A).
    """

    package_name: str
    version: str
    #: Host bundle entry relative to the package root (e.g. ``lib/index.js``).
    bundle_entry: str
    entries: tuple[PluginBundleEntry, ...] = ()
    tgz_data: bytes = b""


class _BoundedTarStream(io.RawIOBase):
    """Decompressed-stream budget reader handed to ``tarfile``.

    Bounds the LOGICAL (decompressed) offset tarfile may address, including
    the PAX/GNU extended-header bodies it reads eagerly while parsing. Each
    ``read`` is clamped to the remaining budget plus one byte: the parser can
    never be handed a larger slice than the bound allows, and crossing the
    bound raises a clean :class:`PluginPackageError`.

    This is NOT a bound on total decompression work: ``gzip`` re-decompresses
    from the start of the stream on a backward seek, and ``tell()`` (the
    logical offset) does not grow for the re-read. Consumers must therefore
    read members in archive order (one forward pass) for the budget to bound
    actual work; :func:`store_plugin_bundle` does exactly that.
    """

    def __init__(self, raw: io.BufferedIOBase, limit: int) -> None:
        super().__init__()
        self._raw = raw
        self._limit = limit

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        remaining = self._limit - self._raw.tell()
        size = remaining + 1 if size < 0 else min(size, remaining + 1)
        chunk = self._raw.read(max(size, 0))
        if self._raw.tell() > self._limit:
            raise PluginPackageError(f"plugin tgz exceeds {self._limit} decompressed stream bytes")
        return chunk

    def readinto(self, buffer: Any) -> int:
        chunk = self.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._raw.seek(offset, whence)

    def tell(self) -> int:
        return self._raw.tell()

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


@contextmanager
def _open_plugin_tar(fileobj: BinaryIO) -> Iterator[tarfile.TarFile]:
    """Open a tgz through the decompressed-stream budget reader.

    The ONLY way this module opens an archive: the gzip layer is ours, and
    tarfile parses the already-decompressed stream so every PAX/GNU header
    body is bounded by :data:`MAX_TAR_STREAM_BYTES`.
    """
    gz = gzip.GzipFile(fileobj=fileobj, mode="rb")
    stream = _BoundedTarStream(gz, MAX_TAR_STREAM_BYTES)
    try:
        try:
            tf = tarfile.open(fileobj=stream, mode="r:")
        except PluginPackageError:
            raise
        except (tarfile.TarError, OSError, EOFError, zlib.error, ValueError) as exc:
            # tarfile reads the first header eagerly; a bad gzip/truncated
            # stream fails here, before any consumer's member loop runs.
            raise PluginPackageError("not a valid gzip tar archive") from exc
        with tf:
            yield tf
    finally:
        stream.close()


def validate_package_name(name: str) -> str:
    """Validate an npm package name, each scoped component as a plain component.

    ``@scope/name`` has exactly one ``/``; both components (and an unscoped
    name) go through :func:`skills._require_plain_component`. npm's own rule
    against leading ``.``/``_`` is enforced on top.
    """
    if not name or len(name) > PACKAGE_NAME_MAX_LENGTH:
        raise PluginPackageError(f"package_name must be 1-{PACKAGE_NAME_MAX_LENGTH} characters")
    components: tuple[str, ...]
    if name.startswith("@"):
        if name.count("/") != 1:
            raise PluginPackageError("scoped package_name must contain exactly one '/'")
        scope, _, plain = name.partition("/")
        components = (scope[1:], plain)
    else:
        if "/" in name:
            raise PluginPackageError("unscoped package_name must not contain '/'")
        components = (name,)
    for component in components:
        try:
            _require_plain_component(component, "package_name component", MAX_COMPONENT_LENGTH)
        except ValueError as exc:
            raise PluginPackageError(str(exc)) from exc
        if component.startswith((".", "_")):
            raise PluginPackageError("package_name components must not start with '.' or '_'")
    return name


def validate_plugin_version(version: str) -> str:
    """Validate a bundle version, rejecting this module's scratch names.

    ``skills.validate_version`` only rejects ``.``/``..``; a plugin version is
    ALSO a path component inside the package directory, which reserves the
    leading-dot namespace for ``.staging``/``.uploads``. A bundle whose version
    were ``.uploads`` would be stored exactly at the artifact-temp path and the
    next attempt's cleanup would delete it (a ``.staging`` version would loop
    forever); any other leading-dot version would collide with future scratch
    directories. npm versions never start with a dot.
    """
    try:
        validated = validate_version(version)
    except ValueError as exc:
        raise PluginPackageError(str(exc)) from exc
    if validated.startswith("."):
        raise PluginPackageError("version must not start with '.'")
    return validated


def plugin_root(data_root: Path) -> Path:
    """Host root under which every plugin tree/artifact lives."""
    return data_root / PLUGIN_ROOT_DIRNAME


def plugin_package_dir(root: Path, package_name: str) -> Path:
    """``<root>/<package_name>`` (nested for scoped names).

    The ONE place the scoped package segment is split into host components;
    every tree/artifact path derives from this.
    """
    return root.joinpath(*package_name.split("/"))


def plugin_artifact_path(root: Path, package_name: str, version: str) -> Path:
    """Retained original ``.tgz`` (sibling of the tree, never inside it).

    ``root`` is :func:`plugin_root` (``<data_root>/plugins``), matching the
    argument :func:`store_plugin_bundle` takes.
    """
    return plugin_package_dir(root, package_name) / (version + ARTIFACT_SUFFIX)


def _prune_empty_dirs(*directories: Path) -> None:
    """Best-effort ``rmdir`` that only ever removes EMPTY directories."""
    for directory in directories:
        try:
            directory.rmdir()
        except OSError:
            pass


def plugin_artifact_temp_path(root: Path, package_name: str, version: str) -> Path:
    """Reserve a unique per-request temp path for an upload's ``.tgz`` bytes.

    The path is unique per request, so concurrent uploads never share a file
    (finding 1). It lives under the package's ``.uploads/`` directory, on the
    same filesystem as the canonical artifact so :func:`promote_plugin_artifact`
    can use an atomic ``os.replace``. Creating the parent is the only I/O; the
    caller writes the bytes in a worker thread and knows the path even if the
    write is raced by cancellation (finding 9).
    """
    validate_package_name(package_name)
    validate_plugin_version(version)
    temp_dir = plugin_package_dir(root, package_name) / ARTIFACT_TEMP_DIRNAME
    temp_dir.mkdir(parents=True, exist_ok=True)
    return temp_dir / f"{version}-{uuid.uuid4().hex}{ARTIFACT_SUFFIX}"


def write_plugin_artifact_temp(temp: Path, data: bytes) -> None:
    """Write an upload's bytes to its already-reserved temp path."""
    with temp.open("xb") as out:
        out.write(data)


def promote_plugin_artifact(temp: Path, target: Path) -> Path:
    """Atomically rename a committed upload's temp file to its canonical path.

    Only call this AFTER the owning row commits (decision B): until then the
    canonical path may belong to a different request's committed row.
    """
    os.replace(temp, target)
    _prune_empty_dirs(temp.parent, temp.parent.parent)
    return target


def discard_plugin_artifact_temp(temp: Path) -> None:
    """Remove THIS request's temp file only, never the canonical artifact.

    A failure is logged (surfaced) rather than silently swallowed; the temp is
    unique and inert, so a stale one can never be mistaken for the artifact.
    """
    try:
        temp.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("plugin upload: cannot remove temporary artifact: %s", exc)
        return
    _prune_empty_dirs(temp.parent, temp.parent.parent)


def plugin_storage_path(package_name: str, version: str) -> str:
    """Container-visible path for a stored bundle (spec §5.4).

    The established meaning of ``storage_path`` is the path the instance sees
    (``Skill.storage_path`` precedent), NOT the host path. The overlay joins it with
    ``bundle_entry`` for the overlay insert.
    """
    return f"{CONTAINER_PLUGIN_ROOT}/{package_name}/{version}"


def normalize_registry_url(url: str) -> str:
    """Validate and normalise a registry base URL (no trailing slash).

    Rejects non-http(s) schemes, userinfo (credentials belong in the Bearer
    token, never the URL), query/fragment components, and a malformed
    authority. ``urlsplit`` itself raises ``ValueError`` for some inputs
    (e.g. ``http://[::1``) and ``parts.port`` raises for a non-numeric port
    (``https://h:abc``); both must be a 4xx, not a 500.
    """
    try:
        parts = urlsplit(url)
        # Accessing .port is what validates it; it is lazy.
        port = parts.port
    except ValueError as exc:
        raise PluginPackageError(f"registry_url is not a valid URL: {exc}") from exc
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise PluginPackageError("registry_url must be an absolute http(s) URL")
    if parts.username is not None or parts.password is not None:
        raise PluginPackageError("registry_url must not contain userinfo")
    if parts.query or parts.fragment:
        raise PluginPackageError("registry_url must not contain a query or fragment")
    if port is not None and not (0 < port < 65536):
        raise PluginPackageError("registry_url has an out-of-range port")
    return url.rstrip("/")


def safe_registry_url(url: str | None) -> str:
    """Display/audit form of a registry URL: userinfo, query, fragment stripped."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        # Malformed authority (e.g. a bad IPv6 literal): never echo it.
        return ""
    host = parts.hostname or ""
    try:
        if parts.port is not None:
            host = f"{host}:{parts.port}"
    except ValueError:
        pass  # malformed port: drop it rather than echo raw authority
    return f"{parts.scheme}://{host}{parts.path}"


def _validate_member_name(raw: str) -> tuple[str, bool]:
    """Normalise a tar member name; return (path, trailing-slash-is-dir).

    Rejects backslashes, absolute paths, empty components, ``..``/``.`` and
    everything else ``_require_plain_component`` rejects, members outside the
    ``package/`` prefix, and any ``node_modules`` component. PAX ``path``
    overrides are already applied by tarfile when this runs, so an overridden
    hostile name is validated exactly like a literal one.
    """
    if "\\" in raw:
        raise PluginPackageError(f"backslash paths are not allowed: {raw!r}")
    is_dir = raw.endswith("/")
    name = raw[:-1] if is_dir else raw
    if not name:
        raise PluginPackageError(f"empty entry path: {raw!r}")
    parts = name.split("/")
    for part in parts:
        try:
            _require_plain_component(part, "tgz entry path", MAX_COMPONENT_LENGTH)
        except ValueError as exc:
            raise PluginPackageError(f"unsafe entry path {raw!r}: {exc}") from exc
    normalized = "/".join(parts)
    if normalized != "package" and not normalized.startswith(PACKAGE_PREFIX):
        raise PluginPackageError(f"entry outside the package/ prefix: {raw!r}")
    if "node_modules" in parts:
        raise PluginPackageError(f"node_modules entries are not allowed: {raw!r}")
    return normalized, is_dir


def _read_bounded(tf: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    """Read one member, enforcing the per-entry cap on ACTUAL bytes.

    Declared sizes (including PAX ``size`` overrides) can lie; the bounded
    read is the real tar-bomb guard, mirroring the skill zip path.
    """
    chunks: list[bytes] = []
    size = 0
    try:
        stream = tf.extractfile(member)
        if stream is None:
            raise PluginPackageError(f"cannot read tgz entry {member.name!r}")
        with stream:
            while chunk := stream.read(_READ_CHUNK):
                size += len(chunk)
                if size > MAX_ENTRY_BYTES:
                    raise PluginPackageError(
                        f"entry exceeds {MAX_ENTRY_BYTES} uncompressed bytes: {member.name!r}"
                    )
                chunks.append(chunk)
    except PluginPackageError:
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error, ValueError) as exc:
        raise PluginPackageError(f"cannot read tgz entry {member.name!r}: {exc}") from exc
    return b"".join(chunks)


def _resolve_tree_path(value: str) -> str | None:
    """Normalise a manifest-declared relative path; None when unsafe/invalid."""
    if "\\" in value:
        return None
    raw = value[2:] if value.startswith("./") else value
    if not raw or raw.startswith("/"):
        return None
    parts = raw.split("/")
    for part in parts:
        try:
            _require_plain_component(part, "bundle path", MAX_COMPONENT_LENGTH)
        except ValueError:
            return None
    if "node_modules" in parts:
        return None
    return "/".join(parts)


def _exports_target(exports: Any, key: str) -> str | None:
    """Resolve ``exports[key]``: a string, or a conditional map's default."""
    if isinstance(exports, str):
        return exports if key == "." else None
    if not isinstance(exports, dict):
        return None
    value = exports.get(key)
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for condition in ("default", "import", "require"):
            candidate = value.get(condition)
            if isinstance(candidate, str):
                return candidate
    return None


def _validate_manifest(raw: bytes, files: set[str]) -> tuple[str, str, str]:
    """Return (package_name, version, bundle_entry) from ``package.json``.

    The dsh declaration gate, the self-contained gate, and the entry
    resolution documented in the module docstring all live here.
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PluginPackageError("package.json is not valid UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise PluginPackageError("package.json must be a JSON object")
    name = data.get("name")
    if not isinstance(name, str):
        raise PluginPackageError("package.json name is required")
    name = validate_package_name(name)
    version_raw = data.get("version")
    if not isinstance(version_raw, str):
        raise PluginPackageError("package.json version is required")
    try:
        version = validate_plugin_version(version_raw)
    except ValueError as exc:
        raise PluginPackageError(f"package.json version: {exc}") from exc

    dsh = data.get("dsh")
    client_decl = dsh.get("client") if isinstance(dsh, dict) else None
    bundle_decl = dsh.get("bundle") if isinstance(dsh, dict) else None
    if not isinstance(client_decl, dict) and not isinstance(bundle_decl, dict):
        raise PluginPackageError(
            "package.json does not declare a dsh plugin (dsh.client / dsh.bundle)"
        )
    # A non-empty ``dependencies`` object is NOT rejected: the spec only forbids
    # external node_modules, and esbuild-bundled plugins legitimately keep
    # their deps listed. Self-containment is the node_modules member guard.
    exports = data.get("exports")
    if isinstance(client_decl, dict):
        # Basis: the repo's real plugin/package.json declares
        # dsh.client.platform == "web".
        if client_decl.get("platform") != "web":
            raise PluginPackageError('dsh.client.platform must be "web"')
        # Basis: it also declares exports["./client"] -> ./lib/client.js.
        client_target = _resolve_tree_path(_exports_target(exports, "./client") or "")
        if client_target is None or client_target not in files:
            raise PluginPackageError(
                "dsh.client requires exports['./client'] pointing at a bundled file"
            )
    if isinstance(bundle_decl, dict):
        # Basis: dsh.bundle.patch -> ./cordis.patch.yml, shipped in "files".
        patch = bundle_decl.get("patch")
        if patch is not None:
            patches = patch if isinstance(patch, list) else [patch]
            for item in patches:
                if not isinstance(item, str) or _resolve_tree_path(item) not in files:
                    raise PluginPackageError("dsh.bundle.patch must reference bundled files")

    entry = _exports_target(exports, ".")
    if entry is None:
        main = data.get("main")
        if isinstance(main, str) and main:
            entry = main
    if entry is None and "lib/index.js" in files:
        entry = "lib/index.js"
    resolved = _resolve_tree_path(entry) if entry else None
    if resolved is None or resolved not in files:
        if isinstance(client_decl, dict):
            raise PluginPackageError(
                "client-only plugins are not supported yet: no host bundle_entry "
                "resolves (exports['.'], main, or lib/index.js)"
            )
        raise PluginPackageError(
            "cannot resolve bundle_entry (exports['.'], main, or lib/index.js)"
        )
    return name, version, resolved


def read_stored_manifest(tree: Path) -> tuple[str, str, str]:
    """Re-derive ``(package_name, version, bundle_entry)`` from a stored tree.

    Upgrade acquisition only records ``staging_path`` for a staged version
    (§5.5): no ``bundle_entry``/``checksum`` is written for the new tree. The
    probe therefore re-reads the manifest from disk on that tree, through the
    SAME :func:`_validate_manifest` gate the archive path uses (dsh declaration,
    self-containment, entry resolution). A tree that no longer satisfies the
    gate -- or a missing/hand-edited one -- fails with
    :class:`PluginPackageError`.

    Only regular, non-symlinked files are considered: ``os.walk`` still LISTS
    a symlinked file under ``followlinks=False`` (that flag only stops it
    descending into symlinked directories), so the explicit
    ``islink``/``isfile`` filter is what keeps this helper honest. The
    extraction path already rejects symlinks; this re-check covers a tree that
    was tampered with on disk.
    """
    if not tree.is_dir():
        raise PluginPackageError(f"stored plugin tree is missing: {tree}")
    manifest_path = tree / MANIFEST_NAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise PluginPackageError("stored plugin tree has no regular package.json")
    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        raise PluginPackageError("stored plugin tree has no readable package.json") from exc
    files: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(tree, followlinks=False):
        dirnames.sort()
        for filename in filenames:
            path = Path(dirpath) / filename
            if path.is_symlink() or not path.is_file():
                continue
            files.add(path.relative_to(tree).as_posix())
    if not files:
        raise PluginPackageError("stored plugin tree is empty")
    return _validate_manifest(raw, files)


def read_plugin_manifest(data: bytes) -> tuple[str, str, str]:
    """Minimal upload identity peek: ``(package_name, version, display_name)``.

    The upload request must name a row before it can return 202, so it reads
    ``package/package.json`` here. Everything else -- safety guards, bundle
    resolution, the dsh declaration/self-containment gate -- stays in the
    acquisition task, so a structurally valid archive with a bad manifest
    still gets a retryable ``error`` row instead of a request-time 4xx. The
    peek is bounded by the same compressed/entry/declared-size caps; it does
    not materialise the tree.
    """
    if len(data) > MAX_COMPRESSED_BYTES:
        raise PluginPackageTooLarge(f"plugin tgz exceeds {MAX_COMPRESSED_BYTES} compressed bytes")
    manifest_key = PACKAGE_PREFIX + MANIFEST_NAME
    raw: bytes | None = None
    count = 0
    declared_total = 0
    try:
        with _open_plugin_tar(io.BytesIO(data)) as tf:
            for member in tf:
                count += 1
                if count > MAX_ENTRIES:
                    raise PluginPackageError(f"plugin tgz exceeds {MAX_ENTRIES} entries")
                if member.name == manifest_key and member.isreg():
                    raw = _read_bounded(tf, member)
                    break
                if member.isreg():
                    if member.size > MAX_ENTRY_BYTES:
                        raise PluginPackageError(
                            f"entry exceeds {MAX_ENTRY_BYTES} uncompressed bytes: {member.name!r}"
                        )
                    declared_total += member.size
                    if declared_total > MAX_UNCOMPRESSED_BYTES:
                        raise PluginPackageError(
                            f"plugin tgz exceeds {MAX_UNCOMPRESSED_BYTES} total uncompressed bytes"
                        )
    except PluginPackageError:
        # PluginPackageError subclasses ValueError: keep the specific reason
        # (size caps, budget, bad member) instead of remapping it below.
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error, ValueError) as exc:
        # ValueError covers e.g. a gzip negative seek; it must be a 4xx, not
        # an unhandled 500. MemoryError is deliberately NOT caught.
        raise PluginPackageError("not a valid gzip tar archive") from exc
    if raw is None:
        raise PluginPackageError("package/package.json is missing")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PluginPackageError("package.json is not valid UTF-8 JSON") from exc
    if not isinstance(manifest, dict):
        raise PluginPackageError("package.json must be a JSON object")
    name_raw = manifest.get("name")
    version_raw = manifest.get("version")
    if not isinstance(name_raw, str) or not isinstance(version_raw, str):
        raise PluginPackageError("package.json name and version are required")
    name = validate_package_name(name_raw)
    try:
        version = validate_plugin_version(version_raw)
    except ValueError as exc:
        raise PluginPackageError(f"package.json version: {exc}") from exc
    declared_display = manifest.get("displayName")
    if isinstance(declared_display, str) and 0 < len(declared_display) <= 128:
        display_name = declared_display
    else:
        display_name = name.rsplit("/", 1)[-1][:128]
    return name, version, display_name


def extract_and_validate(data: bytes) -> PluginBundle:
    """Validate an untrusted plugin tgz and return its bundle metadata.

    Raises :class:`PluginPackageTooLarge` when the compressed bytes exceed the
    cap and :class:`PluginPackageError` for every other violation. Nothing is
    written to disk here; :func:`store_plugin_bundle` extracts the validated
    members.
    """
    if len(data) > MAX_COMPRESSED_BYTES:
        raise PluginPackageTooLarge(f"plugin tgz exceeds {MAX_COMPRESSED_BYTES} compressed bytes")
    return _extract_archive(io.BytesIO(data), data)


def _extract_archive(fileobj: BinaryIO, data: bytes) -> PluginBundle:
    """Validate an opened tgz stream (the body of :func:`extract_and_validate`).

    Split out so a test can pass a counting wrapper and prove that member
    limits fire BEFORE the rest of the archive is materialised.
    """
    with _open_plugin_tar(fileobj) as tf:
        files: dict[str, tarfile.TarInfo] = {}
        dirs: dict[str, tarfile.TarInfo] = {}
        seen: set[str] = set()
        declared_total = 0
        count = 0
        try:
            # Stream member headers one at a time. tarfile only skips a member
            # BODY when the iterator advances, so every cap and guard below
            # fires BEFORE the next member's bytes are consumed: a
            # highly-compressible archive cannot be materialised first.
            for member in tf:
                count += 1
                if count > MAX_ENTRIES:
                    raise PluginPackageError(f"plugin tgz exceeds {MAX_ENTRIES} entries")
                normalized, name_is_dir = _validate_member_name(member.name)
                if normalized in seen:
                    raise PluginPackageError(f"duplicate tgz entry: {member.name!r}")
                seen.add(normalized)
                if len(normalized) > MAX_PATH_LENGTH:
                    raise PluginPackageError(
                        f"entry path exceeds {MAX_PATH_LENGTH} characters: {member.name!r}"
                    )
                # Only regular files and directories. This rejects symlinks,
                # hardlinks, devices, FIFOs, GNU sparse members, and anything
                # else tar can carry; PAX headers are consumed by tarfile itself.
                if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
                    raise PluginPackageError(f"unsupported entry type: {member.name!r}")
                # Old tars mark directories as AREGTYPE with a trailing slash.
                is_dir = member.isdir() or (
                    member.type == tarfile.AREGTYPE and name_is_dir and member.size == 0
                )
                # Declared-size caps apply to EVERY member: a hostile
                # directory size would otherwise be skipped past uncounted.
                if member.size > MAX_ENTRY_BYTES:
                    raise PluginPackageError(
                        f"entry exceeds {MAX_ENTRY_BYTES} uncompressed bytes: {member.name!r}"
                    )
                declared_total += member.size
                if declared_total > MAX_UNCOMPRESSED_BYTES:
                    raise PluginPackageError(
                        f"plugin tgz exceeds {MAX_UNCOMPRESSED_BYTES} total uncompressed bytes"
                    )
                if is_dir:
                    dirs[normalized] = member
                    continue
                if normalized == "package":
                    # A regular file named exactly "package" would extract to
                    # the storage root itself (empty relative path); only the
                    # directory form is a valid prefix marker.
                    raise PluginPackageError(f"entry outside the package/ prefix: {member.name!r}")
                files[normalized] = member
        except PluginPackageError:
            raise
        except (tarfile.TarError, OSError, EOFError, zlib.error, ValueError) as exc:
            # A lying member size (e.g. a PAX override) can run the header
            # scan past the end of the stream; that is a corrupt archive.
            raise PluginPackageError("not a valid gzip tar archive") from exc

        # A file cannot also serve as a directory (entries "a" and "a/b").
        for path in seen:
            parts = path.split("/")
            for depth in range(1, len(parts)):
                if "/".join(parts[:depth]) in files:
                    raise PluginPackageError(f"path collision (file used as directory): {path!r}")

        manifest_key = PACKAGE_PREFIX + MANIFEST_NAME
        if manifest_key not in files:
            raise PluginPackageError("package/package.json is missing")

        # Bounded reads: the actual-size bomb guard, independent of declared
        # (or PAX-overridden) header sizes.
        actual_total = 0
        manifest_bytes = b""
        for normalized, member in files.items():
            payload = _read_bounded(tf, member)
            actual_total += len(payload)
            if actual_total > MAX_UNCOMPRESSED_BYTES:
                raise PluginPackageError(
                    f"plugin tgz exceeds {MAX_UNCOMPRESSED_BYTES} total uncompressed bytes"
                )
            if normalized == manifest_key:
                manifest_bytes = payload

        relative_files = {path[len(PACKAGE_PREFIX) :] for path in files}
        name, version, bundle_entry = _validate_manifest(manifest_bytes, relative_files)

        # Entries keep ARCHIVE order (dict insertion order): storage re-reads
        # the tgz once and writes members in that same order, so it never seeks
        # backwards through the gzip stream (finding 6). ``archive_name`` is the
        # exact member name tarfile will yield, which is what store matches on.
        entries: list[PluginBundleEntry] = []
        for normalized, member in files.items():
            entries.append(
                PluginBundleEntry(
                    path=normalized[len(PACKAGE_PREFIX) :],
                    is_dir=False,
                    executable=bool(member.mode & 0o111),
                    archive_name=member.name,
                )
            )
        for normalized, member in dirs.items():
            relative = normalized[len(PACKAGE_PREFIX) :]
            if relative:
                entries.append(
                    PluginBundleEntry(
                        path=relative,
                        is_dir=True,
                        executable=False,
                        archive_name=member.name,
                    )
                )

    return PluginBundle(
        package_name=name,
        version=version,
        bundle_entry=bundle_entry,
        entries=tuple(entries),
        tgz_data=data,
    )


def _chmod(path: Path, mode: int) -> None:
    # Best-effort: on Windows os.chmod only toggles the read-only flag; the
    # POSIX modes matter on the Linux host where containers read the tree.
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _cleanup_staging(staging: Path) -> None:
    """Remove THIS attempt's staging tree, surfacing (not swallowing) a lock.

    A failure is logged rather than raised over the original error already in
    flight; the next attempt reaps the whole ``.staging/`` directory, so the
    residue is bounded and cannot permanently break storage (finding 5).
    """
    try:
        shutil.rmtree(staging)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("plugin: cannot remove staging directory %s: %s", staging.name, exc)
    else:
        _prune_empty_dirs(staging.parent)


def _extract_bundle_to(staging: Path, bundle: PluginBundle) -> None:
    """Write every validated member in ARCHIVE order in one forward pass.

    ``archive_name`` -> entry maps the iterator's current member to its
    destination. ``tf.extractfile(member)`` then reads the CURRENT member, so
    the gzip stream never seeks backwards: a backward seek rewinds
    ``GzipFile`` to offset 0 and re-decompresses the whole archive, making the
    old path-sorted walk O(n^2) (finding 6).
    """
    by_archive_name = {entry.archive_name: entry for entry in bundle.entries}
    total = 0
    with _open_plugin_tar(io.BytesIO(bundle.tgz_data)) as tf:
        for member in tf:
            entry = by_archive_name.get(member.name)
            if entry is None:
                continue
            dest = staging.joinpath(*entry.path.split("/"))
            if entry.is_dir:
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            stream = tf.extractfile(member)
            if stream is None:
                raise PluginPackageError(f"cannot read tgz entry {member.name!r}")
            written = 0
            with stream, dest.open("wb") as out:
                while chunk := stream.read(_READ_CHUNK):
                    written += len(chunk)
                    total += len(chunk)
                    # Defence in depth: extract_and_validate already proved
                    # these bounds, but store never trusts its input.
                    if written > MAX_ENTRY_BYTES or total > MAX_UNCOMPRESSED_BYTES:
                        raise PluginPackageError("plugin tgz exceeds the uncompressed size caps")
                    out.write(chunk)
            _chmod(dest, 0o755 if entry.executable else 0o644)


def store_plugin_bundle(
    root: Path,
    package_name: str,
    version: str,
    bundle: PluginBundle,
) -> Path:
    """Extract a validated bundle to ``<root>/<package_name>/<version>/``.

    This module does NOT retain the tgz (decision A): a registry tarball is
    re-fetchable, and an upload's only copy is written by the upload request
    (temp -> row commit -> promote). The target directory must not already
    exist; on failure only THIS attempt's staging tree is removed.

    The tree is built under ``<package_dir>/.staging/<version>-<uuid>`` and
    renamed into place atomically, so a crash mid-write never leaves a
    half-tree at the final path and the next attempt can reap the whole
    ``.staging/`` directory. Members are written in archive order, never
    seeking backwards (finding 6). Returns the storage directory; hash it with
    :func:`skill_tree_checksum`.
    """
    validate_package_name(package_name)
    validate_plugin_version(version)
    package_dir = plugin_package_dir(root, package_name)
    target = package_dir / version
    package_dir.mkdir(parents=True, exist_ok=True)
    if target.exists():
        # A pre-existing target is never overwritten and nothing was written,
        # so there is nothing to clean up.
        raise PluginPackageError("plugin version already stored")
    staging_root = package_dir / STAGING_DIRNAME
    staging = staging_root / f"{version}-{uuid.uuid4().hex}"
    try:
        staging_root.mkdir(exist_ok=True)
        staging.mkdir()
        _extract_bundle_to(staging, bundle)
        for dirpath, _dirnames, _filenames in os.walk(staging):
            _chmod(Path(dirpath), 0o755)
        os.replace(staging, target)
        _prune_empty_dirs(staging_root)
    except PluginPackageError:
        _cleanup_staging(staging)
        raise
    except FileExistsError as exc:
        _cleanup_staging(staging)
        raise PluginPackageError("plugin version already stored") from exc
    except OSError as exc:
        _cleanup_staging(staging)
        raise PluginPackageError(f"cannot extract plugin bundle: {exc}") from exc
    except BaseException:
        _cleanup_staging(staging)
        raise
    return target


def remove_plugin_bundle(root: Path, package_name: str, version: str) -> None:
    """Remove a stored bundle tree and its retained artifact (rollback path).

    Empty ``<scope>/<name>`` directories are pruned too, so a rolled-back
    attempt leaves no skeleton behind. ``root`` itself is never removed.
    """
    package_dir = plugin_package_dir(root, package_name)
    shutil.rmtree(package_dir / version, ignore_errors=True)
    try:
        plugin_artifact_path(root, package_name, version).unlink(missing_ok=True)
    except OSError:
        # Best-effort: a file still held open by an in-flight writer cannot be
        # removed here, but that must not mask the original failure.
        pass
    candidates = [package_dir]
    if package_name.startswith("@"):
        candidates.append(package_dir.parent)
    for directory in candidates:
        try:
            directory.rmdir()
        except OSError:
            break


def remove_plugin_package(root: Path, package_name: str) -> None:
    """Remove a package's whole directory: every version, artifact, scratch.

    The last row for a package is the only point at which this is safe: it
    clears superseded upgrade trees and the retained ``.tgz`` files that
    ``remove_plugin_bundle`` (which only knows the current/pending versions)
    would orphan. ``root`` itself is never removed; empty scope/parent
    directories are pruned.
    """
    package_dir = plugin_package_dir(root, package_name)
    shutil.rmtree(package_dir, ignore_errors=True)
    candidates = [package_dir]
    if package_name.startswith("@"):
        candidates.append(package_dir.parent)
    for directory in candidates:
        try:
            directory.rmdir()
        except OSError:
            break


def _parse_integrity(value: str) -> list[bytes]:
    """Collect the sha512 digests from an SRI string (space-separated tokens)."""
    digests: list[bytes] = []
    for token in value.split():
        algorithm, separator, encoded = token.partition("-")
        if not separator or algorithm != "sha512":
            continue
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            continue
        if len(raw) == _SHA512_BYTES:
            digests.append(raw)
    return digests


async def fetch_registry(
    client: httpx.AsyncClient,
    package: str,
    version: str,
    registry_url: str,
    token: str = "",
) -> bytes:
    """Download a registry tarball with verified sha512 integrity.

    Reads the abbreviated packument (scoped name URL-encoded), takes
    ``versions[version].dist.tarball`` + ``dist.integrity``, streams the tgz
    under the compressed cap, and verifies sha512 before returning the bytes.
    The caller supplies the client (the app's shared ``http_client`` in
    production, a mock transport in tests); the explicit per-request timeout
    overrides the shared client's default.
    """
    validate_package_name(package)
    validate_plugin_version(version)
    base = normalize_registry_url(registry_url)
    base_parts = urlsplit(base)
    headers = {"Accept": PACKUMENT_ACCEPT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    packument_url = f"{base}/{quote(package, safe='@')}"
    packument_chunks: list[bytes] = []
    packument_size = 0
    try:
        # follow_redirects: registries (npmmirror) 302 tarballs to a CDN. httpx
        # strips Authorization on any cross-origin redirect, so the Bearer token
        # never reaches a host other than the registry it was issued for.
        async with client.stream(
            "GET", packument_url, headers=headers, timeout=FETCH_TIMEOUT, follow_redirects=True
        ) as response:
            if response.status_code != 200:
                raise PluginFetchError(
                    f"npm registry returned HTTP {response.status_code} for the packument"
                )
            async for chunk in response.aiter_bytes(_READ_CHUNK):
                packument_size += len(chunk)
                if packument_size > MAX_PACKUMENT_BYTES:
                    raise PluginPackageError("registry packument exceeds the size cap")
                packument_chunks.append(chunk)
    except (PluginFetchError, PluginPackageError):
        # Our own classification already applies; ValueError is their base
        # class, so they must be re-raised before the URL catch below.
        raise
    except httpx.TimeoutException as exc:
        raise PluginFetchError("npm registry packument request timed out") from exc
    except httpx.TransportError as exc:
        raise PluginFetchError(f"cannot reach npm registry ({type(exc).__name__})") from exc
    except (ValueError, httpx.InvalidURL) as exc:
        # A malformed registry URL or packument-derived URL must be a 4xx,
        # not an unhandled httpx.InvalidURL (which is not a TransportError).
        raise PluginPackageError(f"npm registry URL is not valid: {exc}") from exc
    try:
        packument = json.loads(b"".join(packument_chunks))
    except ValueError as exc:
        raise PluginPackageError("registry packument is not valid JSON") from exc
    if not isinstance(packument, dict):
        raise PluginPackageError("registry packument is not a JSON object")
    versions = packument.get("versions")
    entry = versions.get(version) if isinstance(versions, dict) else None
    if not isinstance(entry, dict):
        raise PluginPackageError(f"registry packument has no version {version!r}")
    dist = entry.get("dist")
    if not isinstance(dist, dict):
        raise PluginPackageError("registry packument version has no dist metadata")
    tarball = dist.get("tarball")
    integrity = dist.get("integrity")
    if not isinstance(tarball, str) or not tarball:
        raise PluginPackageError("registry packument has no tarball URL")
    if not isinstance(integrity, str):
        raise PluginPackageError(
            "registry tarball has no sha512 integrity; refusing unverified fetch"
        )
    digests = _parse_integrity(integrity)
    if not digests:
        raise PluginPackageError(
            "registry tarball has no sha512 integrity; refusing unverified fetch"
        )
    try:
        tarball_parts = urlsplit(tarball)
        # Accessing .port validates it (lazy); ``https://h:abc`` must be 4xx.
        tarball_port = tarball_parts.port
    except ValueError as exc:
        raise PluginPackageError("registry tarball URL is not a valid URL") from exc
    if (
        tarball_parts.scheme not in {"http", "https"}
        or not tarball_parts.netloc
        or tarball_parts.username is not None
        or tarball_parts.password is not None
        or (tarball_port is not None and not (0 < tarball_port < 65536))
    ):
        raise PluginPackageError("registry tarball URL is not a plain http(s) URL")
    # The token authenticates the registry only: a tarball served from a
    # different origin (CDN) must not receive the credential.
    download_headers: dict[str, str] = {}
    if token and (tarball_parts.scheme, tarball_parts.netloc) == (
        base_parts.scheme,
        base_parts.netloc,
    ):
        download_headers["Authorization"] = f"Bearer {token}"

    chunks: list[bytes] = []
    size = 0
    try:
        async with client.stream(
            "GET", tarball, headers=download_headers, timeout=FETCH_TIMEOUT, follow_redirects=True
        ) as download:
            if download.status_code != 200:
                raise PluginFetchError(
                    f"npm registry returned HTTP {download.status_code} for the tarball"
                )
            declared = download.headers.get("Content-Length")
            if declared is not None and declared.isdigit() and int(declared) > MAX_COMPRESSED_BYTES:
                raise PluginPackageTooLarge(
                    f"plugin tgz exceeds {MAX_COMPRESSED_BYTES} compressed bytes"
                )
            async for chunk in download.aiter_bytes(_READ_CHUNK):
                size += len(chunk)
                if size > MAX_COMPRESSED_BYTES:
                    raise PluginPackageTooLarge(
                        f"plugin tgz exceeds {MAX_COMPRESSED_BYTES} compressed bytes"
                    )
                chunks.append(chunk)
    except (PluginFetchError, PluginPackageError):
        raise
    except httpx.TimeoutException as exc:
        raise PluginFetchError("npm registry tarball download timed out") from exc
    except httpx.TransportError as exc:
        raise PluginFetchError(
            f"npm registry tarball download failed ({type(exc).__name__})"
        ) from exc
    except (ValueError, httpx.InvalidURL) as exc:
        # Same 4xx mapping as the packument request: a malformed dist.tarball
        # (e.g. a bad port) raises httpx.InvalidURL, not a TransportError.
        raise PluginPackageError(f"npm registry tarball URL is not valid: {exc}") from exc
    data = b"".join(chunks)
    actual = hashlib.sha512(data).digest()
    if not any(hmac.compare_digest(actual, digest) for digest in digests):
        raise PluginPackageError("tarball sha512 integrity mismatch")
    return data


def _plugin_error_code(exc: BaseException) -> str:
    """Stable, redacted error code for an acquisition failure row."""
    if isinstance(exc, PluginPackageTooLarge):
        return "plugin_too_large"
    if isinstance(exc, PluginFetchError):
        return "plugin_fetch_failed"
    return "invalid_plugin_package"


async def _transition(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    token: datetime,
    *,
    stage: str,
    state: str | None = None,
    messages: Sequence[str] = (),
    error_detail: str | None = None,
) -> bool:
    """Commit one transition ONLY if this attempt still owns the row.

    Atomic compare-and-set fenced on ``(acquisition_state='pending',
    acquisition_started_at=token)`` -- the ``skill_deps._timeout_if_stale``
    pattern. A superseded attempt (a newer attempt, a watchdog, or a sweep
    changed the state/start time) matches zero rows and must abandon without
    touching disk. The bounded log tail is computed from a fresh read, but the
    guard -- not the read -- decides the write, so a losing append is dropped
    rather than resurrecting a finished row.
    """
    async with sessionmaker() as db:
        plugin = await db.get(Plugin, plugin_id)
        if plugin is None:
            return False
        values: dict[str, Any] = {"acquisition_stage": stage}
        if state is not None:
            values["acquisition_state"] = state
        if error_detail is not None:
            values["error_detail"] = error_detail
        if messages:
            values["acquisition_log"] = append_log(
                plugin.acquisition_log, list(messages), stage=stage
            )
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(Plugin)
                .where(
                    Plugin.id == plugin_id,
                    Plugin.acquisition_state == "pending",
                    Plugin.acquisition_started_at == token,
                )
                .values(**values)
            ),
        )
        await db.commit()
        return bool(result.rowcount)


async def _mark_acquisition_error(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    token: datetime,
    exc: BaseException,
) -> None:
    """Record a retryable ``error`` row, fenced so a loser cannot clobber."""
    detail = redact_line(str(exc)) or "plugin acquisition failed"
    code = _plugin_error_code(exc)
    recorded = await _transition(
        sessionmaker,
        plugin_id,
        token,
        stage="error",
        state="error",
        messages=[f"error: {code}: {detail}"],
        error_detail=detail,
    )
    if not recorded:
        logger.info("plugin %s: superseded attempt did not record its error", plugin_id)


#: Last fence token this process handed out. ``datetime.now`` is coarse on
#: some platforms (the Windows clock ticks in ~15 ms), so two attempts started
#: in the same tick would otherwise share a token and the fence could not tell
#: them apart -- the losing attempt would "win" a write it does not own.
_last_attempt_token: datetime | None = None


def next_attempt_token() -> datetime:
    """A fence token that is strictly newer than every token this process issued.

    Process-local by design: only the public listener serves the admin API, so
    it is the only writer of these tokens (the same single-writer assumption
    the startup sweep makes). Persisted row states still serialize across
    processes; this guard only removes the same-tick collision.
    """
    global _last_attempt_token
    token = utcnow()
    if _last_attempt_token is not None and token <= _last_attempt_token:
        token = _last_attempt_token + timedelta(microseconds=1)
    _last_attempt_token = token
    return token


async def _begin_attempt(
    sessionmaker: async_sessionmaker[AsyncSession], plugin_id: uuid.UUID
) -> datetime | None:
    """Start an attempt and return its fence token, or ``None`` when terminal.

    The entry guard is part of the same conditional statement: only a row in
    ``pending``/``error`` at stage ``fetch``/``extract``/``error`` is
    incremented. Stage ``error`` must be accepted because a failed attempt
    records it, and because a crash between this increment and the first fenced
    transition leaves a ``pending`` row still carrying it; rejecting it would
    make every failure permanently un-retryable, defeating the documented retry
    contract. ``discover`` (validated, awaiting the probe) and ``ready`` are
    terminal for this service. ``acquisition_attempts`` is incremented with SQL
    arithmetic, never read-modify-written, so two interleaved attempts both
    count. ``acquisition_started_at`` becomes this attempt's token; the LAST
    incrementer owns the row and every earlier token is stale (fenced out).
    Committed before any I/O so a crash cannot lose the counter/start time.
    """
    token = next_attempt_token()
    async with sessionmaker() as db:
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(Plugin)
                .where(
                    Plugin.id == plugin_id,
                    Plugin.acquisition_state.in_(("pending", "error")),
                    Plugin.acquisition_stage.in_(("fetch", "extract", "error")),
                )
                .values(
                    acquisition_attempts=Plugin.acquisition_attempts + 1,
                    acquisition_started_at=token,
                    acquisition_state="pending",
                    error_detail="",
                )
            ),
        )
        await db.commit()
        return token if result.rowcount else None


def _reap_dir(path: Path, what: str) -> None:
    """Remove one residue path, surfacing a failure instead of swallowing it."""
    if not path.exists():
        return
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        logger.warning("plugin: cannot clean up leftover %s: %s", what, exc)
        raise PluginPackageError(
            f"cannot clean up leftover {what} from a previous attempt "
            f"({type(exc).__name__}); retry after releasing it"
        ) from exc


def _reap_artifact_temps(
    root: Path, package_name: str, acquisition_version: str, *, source_type: str
) -> None:
    """Drop an upload's leftover temps, finishing a promote that never happened.

    A crash between the upload row's commit and its ``os.replace`` leaves a
    committed ``upload`` row whose canonical ``.tgz`` never appeared; that
    request's temp under ``.uploads/`` is then the ONLY copy of the bytes. The
    endpoint compensates by removing such a row, but when it cannot, reaping
    the temp would make the row unrecoverable (acquisition reads the canonical
    path only, and a re-upload 409s). So a temp naming this attempt's version
    is promoted into the canonical path instead of being deleted. Once the
    canonical artifact exists every temp is residue, and a registry source
    never retains bytes, so both reap everything.
    """
    temp_dir = plugin_package_dir(root, package_name) / ARTIFACT_TEMP_DIRNAME
    if not temp_dir.exists():
        return
    canonical = plugin_artifact_path(root, package_name, acquisition_version)
    if source_type == "upload" and not canonical.exists():
        prefix = f"{acquisition_version}-"
        rescued = next(
            (
                path
                for path in sorted(temp_dir.iterdir())
                if path.name.startswith(prefix) and path.name.endswith(ARTIFACT_SUFFIX)
            ),
            None,
        )
        if rescued is not None:
            try:
                promote_plugin_artifact(rescued, canonical)
            except OSError as exc:
                logger.warning("plugin: cannot restore the upload artifact: %s", exc)
                raise PluginPackageError(
                    "cannot restore the retained upload artifact "
                    f"({type(exc).__name__}); retry after releasing it"
                ) from exc
    if not temp_dir.exists():
        return
    for path in temp_dir.iterdir():
        _reap_dir(path, "artifact temp")
    _prune_empty_dirs(temp_dir)


def _reap_attempt_residue(
    root: Path,
    package_name: str,
    acquisition_version: str,
    *,
    live_version: str,
    live_storage_path: str,
    source_type: str,
    is_upgrade: bool,
) -> None:
    """Drop output a crashed attempt left, WITHOUT touching the serving tree.

    Every attempt reaps the per-package staging and upload-temp directories.
    A stored tree is residue unless it is the CURRENTLY SERVING tree: during a
    upgrade ``acquisition_version`` is ``pending_version`` while ``version``
    keeps serving, so the live tree and its retained upload artifact must
    survive untouched. A non-upgrade row only reaches acquisition while
    ``pending``/``error`` (only ``ready`` plugins may be enabled), so its own
    target tree is never serving and is reaped -- that is what makes a retry
    after a failed compatibility probe re-store instead of failing
    ``plugin version already stored`` forever.
    """
    package_dir = plugin_package_dir(root, package_name)
    _reap_dir(package_dir / STAGING_DIRNAME, "staging")
    _reap_artifact_temps(root, package_name, acquisition_version, source_type=source_type)
    if is_upgrade and acquisition_version == live_version and live_storage_path:
        # Same-version upgrade: the target IS the serving tree; keep it.
        return
    _reap_dir(package_dir / acquisition_version, "stored bundle")


async def _acquire(
    plugin_id: uuid.UUID,
    *,
    sessionmaker: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    config: PlatformConfig,
    secret_box: SecretBox,
    token: datetime,
) -> None:
    async with sessionmaker() as db:
        plugin = await db.get(Plugin, plugin_id)
        if plugin is None:
            return
        package_name = plugin.package_name
        version = plugin.version
        pending_version = plugin.pending_version
        acquisition_version = pending_version or version
        source_type = plugin.source_type
        registry_url = plugin.registry_url or ""
        registry_token_encrypted = plugin.registry_token_encrypted
        live_storage_path = plugin.storage_path

    root = plugin_root(config.data_root)
    is_upgrade = pending_version is not None

    # First fenced write proves this attempt still owns the row BEFORE any disk
    # or network work; a superseded attempt returns without side effects.
    if source_type == "registry":
        label = safe_registry_url(registry_url) or "the configured registry"
        owned = await _transition(
            sessionmaker,
            plugin_id,
            token,
            stage="fetch",
            state="pending",
            messages=[f"fetching {package_name}@{acquisition_version} from {label}"],
        )
    else:
        owned = await _transition(
            sessionmaker,
            plugin_id,
            token,
            stage="extract",
            state="pending",
            messages=["reading the retained upload artifact"],
        )
    if not owned:
        logger.info("plugin %s: attempt superseded before acquisition I/O", plugin_id)
        return

    await asyncio.to_thread(
        _reap_attempt_residue,
        root,
        package_name,
        acquisition_version,
        live_version=version,
        live_storage_path=live_storage_path,
        source_type=source_type,
        is_upgrade=is_upgrade,
    )

    if source_type == "registry":
        registry_token = (
            secret_box.decrypt(registry_token_encrypted) if registry_token_encrypted else ""
        )
        try:
            data = await fetch_registry(
                client, package_name, acquisition_version, registry_url, registry_token
            )
        finally:
            registry_token = ""
        if not await _transition(
            sessionmaker,
            plugin_id,
            token,
            stage="extract",
            state="pending",
            messages=["tarball downloaded and integrity verified; extracting"],
        ):
            return
    else:
        artifact = plugin_artifact_path(root, package_name, acquisition_version)
        try:
            data = await asyncio.to_thread(artifact.read_bytes)
        except FileNotFoundError as exc:
            raise PluginPackageError(
                "retained upload artifact is missing; re-upload the .tgz"
            ) from exc

    bundle = await asyncio.to_thread(extract_and_validate, data)
    if (bundle.package_name, bundle.version) != (package_name, acquisition_version):
        raise PluginPackageError("tarball manifest name/version does not match the registration")
    target = await asyncio.to_thread(
        store_plugin_bundle, root, package_name, acquisition_version, bundle
    )
    checksum = await asyncio.to_thread(skill_tree_checksum, target)
    bundle_path = plugin_storage_path(package_name, acquisition_version)

    async with sessionmaker() as db:
        plugin = await db.get(Plugin, plugin_id)
        if plugin is None:
            return
        # Deliberately still ``pending``: only ready plugins may be enabled,
        # and readiness is what the compatibility probe establishes.
        stored_line = (
            f"bundle staged at {bundle_path}" if is_upgrade else f"bundle stored at {bundle_path}"
        )
        values: dict[str, Any] = {
            "acquisition_state": "pending",
            "acquisition_stage": "discover",
            "error_detail": "",
            "acquisition_log": append_log(
                plugin.acquisition_log,
                [stored_line, "awaiting compatibility probe"],
                stage="discover",
            ),
        }
        if is_upgrade:
            # presence of ``staging_path`` is the "staged tree is ready" marker
            # the upgrade probe keys on; the path itself is informational (the
            # host tree is re-derived from package_name/pending_version). The
            # live version and its storage_path/bundle_entry/checksum keep
            # serving meanwhile.
            values["staging_path"] = bundle_path
        else:
            values["storage_path"] = bundle_path
            values["bundle_entry"] = bundle.bundle_entry
            values["checksum"] = checksum
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(Plugin)
                .where(
                    Plugin.id == plugin_id,
                    Plugin.acquisition_state == "pending",
                    Plugin.acquisition_started_at == token,
                )
                .values(**values)
            ),
        )
        if not result.rowcount:
            await db.rollback()
            logger.info("plugin %s: attempt superseded before final transition", plugin_id)
            return
        if source_type == "registry":
            await record(
                db,
                action="plugin.fetch",
                actor_type="system",
                target_type="plugin",
                target_id=str(plugin_id),
                detail={
                    "package_name": package_name,
                    "version": acquisition_version,
                    "source_type": source_type,
                    "registry": safe_registry_url(registry_url),
                    "checksum": checksum,
                },
            )
        await db.commit()


async def acquire_plugin(
    plugin_id: uuid.UUID,
    *,
    sessionmaker: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    config: PlatformConfig,
    secret_box: SecretBox,
) -> None:
    """Fetch/receive -> extract -> validate -> store one plugin bundle.

    The background acquisition task calls this; it depends on no FastAPI
    request object. It is a NO-OP unless the row is ``pending``/``error`` at
    stage ``fetch``/``extract``/``error`` (``error`` being where a failure
    records itself, so a failed row is re-runnable); ``discover`` and ``ready``
    are terminal for this service (retry/sweep/watchdog key on stage, not just
    state).
    Every progress/state transition is fenced on this attempt's token so two
    interleaved attempts cannot clobber each other. Success leaves the row
    ``pending`` at stage ``discover`` (``storage_path`` / ``bundle_entry`` /
    ``checksum`` set, or ``staging_path`` for an upgrade) -- the compatibility
    probe then transitions it to ``ready``/``error``. Failure records a
    retryable ``error`` row and is not re-raised (matching ``run_skill_deps``),
    except cancellation.
    """
    token: datetime | None = None
    try:
        # Own the attempt bookkeeping before any I/O: attempts +1, started_at
        # token, stale error_detail cleared (skill_deps ownership split). The
        # entry guard lives in the same statement; ``None`` means terminal.
        token = await _begin_attempt(sessionmaker, plugin_id)
        if token is None:
            return
        await _acquire(
            plugin_id,
            sessionmaker=sessionmaker,
            client=client,
            config=config,
            secret_box=secret_box,
            token=token,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if token is None:
            # The attempt could not even start (e.g. the database is down);
            # there is no fenced token to write with. Log without the
            # exception text, which may carry SQL parameters.
            logger.error(
                "plugin %s: acquisition attempt start failed (%s)",
                plugin_id,
                type(exc).__name__,
            )
            return
        try:
            await _mark_acquisition_error(sessionmaker, plugin_id, token, exc)
        except Exception as mark_exc:
            # Suppress the chained context so a possibly secret-bearing
            # exception is never printed alongside the inner failure.
            mark_exc.__suppress_context__ = True
            logger.error(
                "plugin %s: failed to record acquisition error", plugin_id, exc_info=mark_exc
            )


# Re-exported so callers hash plugin trees with the exact skill semantics
# (SHA-256, sorted relative paths + length-prefixed file bytes, 64 hex).
__all__ = [
    "CONTAINER_PLUGIN_ROOT",
    "MAX_COMPRESSED_BYTES",
    "MAX_ENTRIES",
    "MAX_ENTRY_BYTES",
    "MAX_TAR_STREAM_BYTES",
    "MAX_UNCOMPRESSED_BYTES",
    "PluginBundle",
    "PluginBundleEntry",
    "PluginFetchError",
    "PluginPackageError",
    "PluginPackageTooLarge",
    "acquire_plugin",
    "discard_plugin_artifact_temp",
    "extract_and_validate",
    "fetch_registry",
    "normalize_registry_url",
    "plugin_artifact_path",
    "plugin_artifact_temp_path",
    "plugin_package_dir",
    "plugin_root",
    "plugin_storage_path",
    "promote_plugin_artifact",
    "read_plugin_manifest",
    "read_stored_manifest",
    "remove_plugin_bundle",
    "remove_plugin_package",
    "safe_registry_url",
    "skill_tree_checksum",
    "store_plugin_bundle",
    "validate_package_name",
    "validate_plugin_version",
    "write_plugin_artifact_temp",
]
