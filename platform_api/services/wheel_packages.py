"""Validation and storage of uploaded offline wheel archives (catalog §4.2).

The offline staging path accepts a zip whose entries are individually built
``.whl`` files and writes them into the shared wheelhouse, the same directory
pip downloads and the instance read-only mount use. Instances then install
pinned packages from that wheelhouse with no network access.

This module parses UNTRUSTED archives, so it mirrors the zip guards in
``skill_packages`` before anything touches the filesystem:

* compressed size cap (200 MiB) checked on the raw bytes;
* declared entry count (500), per-entry uncompressed size (100 MiB) and total
  uncompressed size (1 GiB) checked from the central directory, AND every
  entry is read back with bounded reads so a header that lies about its size
  cannot slip a zip bomb past the declared-size checks; the entry-count cap is
  also pre-checked from the EOCD (zip64-aware) before ``zipfile`` materialises
  every ``ZipInfo``;
* entries MUST be regular files at the archive root: no directories, no
  nested or absolute paths, no ``..``/backslash traversal, no symlinks or
  other non-regular entries, no duplicate names (compared case-insensitively,
  because the wheelhouse may sit on a case-insensitive filesystem), and no
  non-``.whl`` files;
* every filename goes through :func:`skills._require_plain_component`, then
  :func:`python_packages.parse_wheel_filename` and
  :func:`python_packages.wheel_tag_compatible` (§4.5) so a wheel that the
  cp311/manylinux runtime could never install is rejected up front.

Validation is fail-closed all-or-nothing: the archive is fully validated
(including bounded reads of every entry) before the wheelhouse is touched, so
one bad entry rejects the whole upload and writes nothing. Storage then
streams each entry into a staging directory inside the wheelhouse and moves
the files into place, so no path outside ``wheelhouse_dir`` is ever written.
Re-uploading an identical filename atomically replaces the previous wheel
(idempotent re-upload, e.g. after fetching a rebuilt wheel).

Caps are deliberately larger than the skill caps because wheels are binaries.
1 GiB aggregate (not 500 x 100 MiB) bounds a lying-header archive while still
being far above a realistic closure of already-compressed wheels.

Known limitations (deliberate, deferred):

* Validation reads every entry once (bounded, discarded) and storage reads it
  again to write, rather than buffering the whole archive; peak memory stays
  bounded by the chunk size instead of the uncompressed total.
* A filesystem failure during the final rename phase (ENOSPC, EACCES, ...)
  is mapped to 400 ``invalid_wheel_package``; because content was already
  validated, only that rare post-validation failure could leave a partial
  update. Validation failures always write nothing.
* The request body is always parsed as a zip; the multipart filename is not
  inspected.
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from platform_api.services.python_packages import (
    parse_wheel_filename,
    wheel_tag_compatible,
)
from platform_api.services.skills import _require_plain_component

#: Upper bound on the uploaded compressed zip (200 MiB).
MAX_COMPRESSED_BYTES = 200 * 1024 * 1024
#: Upper bound on the total uncompressed payload (1 GiB).
MAX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024
#: Upper bound on a single wheel inside the archive (100 MiB).
MAX_ENTRY_BYTES = 100 * 1024 * 1024
#: A realistic closure stays well under this; bounds header-only attacks.
MAX_ENTRIES = 500
#: Filesystem convention for a single path component.
MAX_FILENAME_LENGTH = 255

_READ_CHUNK = 1024 * 1024
_WHEEL_SUFFIX = ".whl"
#: End-of-central-directory structures, used to reject a huge declared entry
#: count before ``zipfile`` parses every ``ZipInfo``. A 300k-entry archive
#: measured ~16s / 184 MB of ZipInfo objects before the post-open check.
_EOCD_SIG = b"PK\x05\x06"
_ZIP64_EOCD_SIG = b"PK\x06\x06"
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"
_EOCD_MIN_SIZE = 22
_EOCD_MAX_COMMENT = 0xFFFF


class WheelPackageError(ValueError):
    """A wheel zip failed validation (maps to 400 ``invalid_wheel_package``)."""


class WheelPackageTooLarge(WheelPackageError):
    """The compressed archive exceeds the upload cap (maps to 413)."""


@dataclass(frozen=True)
class WheelPackage:
    """A validated wheel archive, ready for :func:`store_wheels`."""

    filenames: tuple[str, ...]
    """Validated archive-relative wheel filenames, sorted."""
    zip_data: bytes
    """The original zip bytes, re-read at store time to stream entries."""

    @property
    def count(self) -> int:
        return len(self.filenames)


def _entry_mode(info: zipfile.ZipInfo) -> int:
    return (info.external_attr >> 16) & 0xFFFF


def _read_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> int:
    """Read one entry, enforcing the per-entry cap on ACTUAL bytes.

    Declared sizes can lie; the bounded read is the real zip-bomb guard. The
    payload is discarded (only its size matters here), so memory stays bounded
    by ``_READ_CHUNK`` no matter what the central directory claims.
    """
    size = 0
    try:
        with zf.open(info) as stream:
            while chunk := stream.read(_READ_CHUNK):
                size += len(chunk)
                if size > MAX_ENTRY_BYTES:
                    raise WheelPackageError(
                        f"entry exceeds {MAX_ENTRY_BYTES} uncompressed bytes: {info.filename!r}"
                    )
    except WheelPackageError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        RuntimeError,
        NotImplementedError,
        ValueError,
        OSError,
        zlib.error,
        EOFError,
    ) as exc:
        # Corrupt streams surface here: a bogus EOCD offset gives a
        # negative-seek ValueError, a corrupt deflate stream a zlib.error, etc.
        raise WheelPackageError(f"cannot read zip entry {info.filename!r}: {exc}") from exc
    return size


def _validate_entry(raw: str, info: zipfile.ZipInfo) -> str:
    """Validate one archive entry as a root-level, tag-compatible wheel."""
    if not raw:
        raise WheelPackageError("empty entry name")
    if raw.endswith("/"):
        raise WheelPackageError(f"directory entries are not allowed: {raw!r}")
    if "/" in raw or "\\" in raw:
        raise WheelPackageError(f"wheel entries must be at the archive root: {raw!r}")
    try:
        _require_plain_component(raw, "wheel filename", MAX_FILENAME_LENGTH)
    except ValueError as exc:
        raise WheelPackageError(f"unsafe wheel filename {raw!r}: {exc}") from exc
    if not raw.endswith(_WHEEL_SUFFIX):
        raise WheelPackageError(f"only .whl files are allowed in a wheel upload: {raw!r}")

    mode = _entry_mode(info)
    if stat.S_ISLNK(mode):
        raise WheelPackageError(f"symlink entries are not allowed: {raw!r}")
    # Some tools store permission bits without file-type bits; only reject
    # when a type is declared and it is not a regular file.
    if stat.S_IFMT(mode) and not stat.S_ISREG(mode):
        raise WheelPackageError(f"unsupported entry type: {raw!r}")

    if parse_wheel_filename(raw) is None:
        raise WheelPackageError(f"malformed wheel filename: {raw!r}")
    if not wheel_tag_compatible(raw):
        raise WheelPackageError(
            f"wheel tag is incompatible with the cp311/manylinux runtime: {raw!r}"
        )
    return raw


def _declared_entry_count(data: bytes) -> int | None:
    """Best-effort total entry count from the EOCD, zip64-aware.

    Returns ``None`` when the tail cannot be parsed, in which case the caller
    relies on the post-open count check. A lying EOCD can only under-report
    here (the post-open check still runs), but rejecting an over-reported
    count early avoids materialising hundreds of thousands of ``ZipInfo``
    objects just to reject them.
    """
    start = max(0, len(data) - (_EOCD_MAX_COMMENT + _EOCD_MIN_SIZE))
    index = data.rfind(_EOCD_SIG, start)
    if index < 0 or index + _EOCD_MIN_SIZE > len(data):
        return None
    total = int.from_bytes(data[index + 10 : index + 12], "little")
    if total != 0xFFFF:
        return total
    # zip64: the locator sits immediately before the classic EOCD record.
    locator = data.rfind(_ZIP64_LOCATOR_SIG, start, index)
    if locator < 0 or locator + 20 > index:
        return None
    record_offset = int.from_bytes(data[locator + 8 : locator + 16], "little")
    if record_offset + 56 > len(data):
        return None
    if data[record_offset : record_offset + 4] != _ZIP64_EOCD_SIG:
        return None
    return int.from_bytes(data[record_offset + 32 : record_offset + 40], "little")


def validate_wheel_package(data: bytes) -> WheelPackage:
    """Validate an untrusted wheel zip and return its filenames.

    Raises :class:`WheelPackageTooLarge` when the compressed bytes exceed the
    upload cap, and :class:`WheelPackageError` for every other violation.
    Nothing is written; :func:`store_wheels` performs the extraction.
    """
    if len(data) > MAX_COMPRESSED_BYTES:
        raise WheelPackageTooLarge(f"wheel zip exceeds {MAX_COMPRESSED_BYTES} compressed bytes")
    declared = _declared_entry_count(data)
    if declared is not None and declared > MAX_ENTRIES:
        raise WheelPackageError(f"wheel zip exceeds {MAX_ENTRIES} entries")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        NotImplementedError,
        ValueError,
        OSError,
    ) as exc:
        # Structurally corrupt archives surface here (bad EOCD offset, invalid
        # filename encoding, truncated headers, ...).
        raise WheelPackageError("not a valid zip archive") from exc
    with zf:
        infos = zf.infolist()
        if not infos:
            raise WheelPackageError("wheel zip is empty")
        # Defence in depth: the EOCD pre-check may be lied about.
        if len(infos) > MAX_ENTRIES:
            raise WheelPackageError(f"wheel zip exceeds {MAX_ENTRIES} entries")

        files: list[zipfile.ZipInfo] = []
        # Case-insensitive duplicate detection: the wheelhouse may sit on a
        # case-insensitive filesystem (Windows host / Docker Desktop bind), so
        # two names differing only by case would stage to the same file and
        # break the all-or-nothing guarantee after a partial write.
        names: dict[str, str] = {}
        declared_total = 0
        for info in infos:
            name = _validate_entry(info.filename, info)
            folded = name.casefold()
            if folded in names:
                raise WheelPackageError(
                    f"duplicate zip entry (case-insensitive): {info.filename!r}"
                )
            names[folded] = name
            if info.file_size > MAX_ENTRY_BYTES:
                raise WheelPackageError(
                    f"entry exceeds {MAX_ENTRY_BYTES} uncompressed bytes: {info.filename!r}"
                )
            declared_total += info.file_size
            if declared_total > MAX_UNCOMPRESSED_BYTES:
                raise WheelPackageError(
                    f"wheel zip exceeds {MAX_UNCOMPRESSED_BYTES} total uncompressed bytes"
                )
            files.append(info)

        # Bounded reads prove the declared sizes; discard the bytes (storage
        # re-streams the same verified entries).
        actual_total = 0
        for info in files:
            actual_total += _read_bounded(zf, info)
            if actual_total > MAX_UNCOMPRESSED_BYTES:
                raise WheelPackageError(
                    f"wheel zip exceeds {MAX_UNCOMPRESSED_BYTES} total uncompressed bytes"
                )

    return WheelPackage(filenames=tuple(sorted(names.values())), zip_data=data)


def _chmod(path: Path, mode: int) -> None:
    # Best-effort: on Windows os.chmod only toggles the read-only flag; the
    # POSIX mode matters on the Linux host that mounts the wheelhouse.
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def store_wheels(wheelhouse_dir: Path, package: WheelPackage) -> tuple[str, ...]:
    """Write validated wheels into ``wheelhouse_dir``; return their filenames.

    Entries are streamed into a staging directory inside the wheelhouse and
    then moved into place with ``os.replace`` (atomic on the same filesystem),
    so a same-name wheel is replaced rather than partially overwritten. The
    wheelhouse directory is created if absent. On failure the staging
    directory is removed; a validation failure never reaches this function.
    """
    staging: Path | None = None
    try:
        wheelhouse_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=wheelhouse_dir, prefix=".wheel-upload-", suffix=".tmp"))
        targets: list[tuple[Path, Path]] = []
        with zipfile.ZipFile(io.BytesIO(package.zip_data)) as zf:
            by_name = {info.filename: info for info in zf.infolist()}
            for name in package.filenames:
                info = by_name[name]
                staged = staging / name
                written = 0
                with zf.open(info) as src, staged.open("wb") as out:
                    while chunk := src.read(_READ_CHUNK):
                        written += len(chunk)
                        # Defence in depth: validation already proved the cap.
                        if written > MAX_ENTRY_BYTES:
                            raise WheelPackageError(
                                f"entry exceeds {MAX_ENTRY_BYTES} uncompressed bytes: {name!r}"
                            )
                        out.write(chunk)
                _chmod(staged, 0o644)
                targets.append((staged, wheelhouse_dir / name))
        # Only after every entry is staged do the final atomic moves run.
        for staged, dest in targets:
            os.replace(staged, dest)
        return package.filenames
    except WheelPackageError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError, zlib.error) as exc:
        # Defence in depth: validation rejects collisions and corrupt streams,
        # but any residual filesystem failure (including creating the
        # wheelhouse or staging directory) must surface as a 400, not a 500.
        raise WheelPackageError(f"cannot store wheel package: {exc}") from exc
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
