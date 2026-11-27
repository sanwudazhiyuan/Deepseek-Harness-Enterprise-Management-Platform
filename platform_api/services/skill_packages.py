"""Validation and storage of uploaded skill zip packages.

A skill zip carries ``SKILL.md`` (YAML frontmatter with ``name`` and
``description``) plus optional supporting resources and a ``requirements.txt``.
The **skill root** is the directory containing ``SKILL.md``: either the archive
root or a single top-level directory. Everything else is stored alongside it.

This module parses UNTRUSTED archives, so it defends against the usual zip
attacks before anything touches the filesystem:

* compressed size cap (50 MB) checked on the raw bytes;
* declared entry count (2000), per-entry uncompressed size (50 MB) and total
  uncompressed size (200 MB) checked from the central directory, AND every
  entry is read back with bounded reads so a header that lies about its size
  cannot slip a zip bomb past the declared-size checks;
* absolute paths, ``..`` traversal, backslash paths, duplicate entries and
  symlink (or other non-regular/non-directory) entries are rejected; every
  path component goes through :func:`skills._require_plain_component`.

``requirements.txt`` is only READ here (raw text, from the skill root); the
upload endpoint validates it against the online/offline mode and the A3
background task resolves it. The raw text is never written to the pinned-only
``Skill.requirements`` column.

Storage extracts the tree to ``<root>/<skill_id>/<version>/`` with directories
0755, regular files 0644 and executable scripts 0755 (exec bit taken from the
zip external attributes). On Windows ``os.chmod`` only toggles the read-only
flag, so mode enforcement is best-effort there; the POSIX modes matter on the
Linux host where containers read the tree. The checksum hashes the sorted
extracted tree (relative paths + file bytes, length-prefixed) so it is stable
across re-zips of identical content regardless of zip metadata.

Known limitations (deliberate, deferred):

* Validation reads each entry fully into memory (bounded by the per-entry cap)
  rather than scanning-and-discarding; a streaming scan would lower peak memory.
* The file/dir collision check builds path prefixes linearly per entry; fine at
  the 2000-entry cap but not optimised for very deep trees.
* Upload dispatch is by ``.zip`` filename, not content sniffing.
* macOS ``__MACOSX`` resource-fork entries are not tolerated (they fail the
  plain-component / manifest rules like any other stray entry).
* Filesystem failures at extraction (ENOSPC, EACCES, ...) are mapped to 400
  ``invalid_skill_package``; there is no separate 5xx distinction for them.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from platform_api.services.skills import (
    MAX_SKILL_BYTES,
    _require_plain_component,
    validate_skill_markdown,
    validate_version,
)

MAX_COMPRESSED_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_ENTRY_BYTES = 50 * 1024 * 1024
MAX_ENTRIES = 2000
#: Filesystem convention for a single path component (the skill name itself
#: keeps the tighter 128-character limit from ``skills``).
MAX_COMPONENT_LENGTH = 255
#: Cap on a whole entry path. Per-component checks alone still allow a path
#: long enough to trigger ENAMETOOLONG at extraction; this bounds the stored
#: skill-root-relative path too (the root prefix only shortens it).
MAX_PATH_LENGTH = 1024
#: SKILL.md content cap; the single shared 2 MB constant from ``skills`` so the
#: zip manifest and the single-file upload path can never drift apart.
MAX_MANIFEST_BYTES = MAX_SKILL_BYTES

SKILL_MANIFEST = "SKILL.md"
REQUIREMENTS_FILE = "requirements.txt"

_READ_CHUNK = 1024 * 1024


class SkillPackageError(ValueError):
    """A skill zip failed validation (maps to 400 ``invalid_skill_package``)."""


class SkillPackageTooLarge(SkillPackageError):
    """The compressed archive exceeds the upload cap (maps to 413)."""


@dataclass(frozen=True)
class SkillPackageEntry:
    """One validated archive entry, relative to the skill root."""

    #: Skill-root-relative path, ``/``-separated, no trailing slash.
    path: str
    is_dir: bool
    executable: bool
    #: Original zip entry name, used to stream the bytes back out at store time.
    archive_name: str


@dataclass(frozen=True)
class SkillPackage:
    """A validated skill zip, ready for :func:`store_skill_package`.

    The original zip bytes are kept so extraction can stream entry-by-entry
    instead of holding the whole uncompressed tree (up to 200 MB) in memory.
    """

    name: str
    description: str
    #: Raw ``requirements.txt`` text from the skill root; ``""`` if absent.
    requirements_text: str
    #: ``""`` when the skill root is the archive root, else ``"<topdir>/"``.
    root_prefix: str
    entries: tuple[SkillPackageEntry, ...] = ()
    zip_data: bytes = b""


def _entry_mode(info: zipfile.ZipInfo) -> int:
    return (info.external_attr >> 16) & 0xFFFF


def _validate_entry_name(raw: str) -> tuple[str, bool]:
    """Return the normalised path and whether the entry is a directory.

    Rejects backslashes, absolute paths, empty components (``a//b``, leading
    ``/``), and anything ``_require_plain_component`` rejects (``..``, ``.``,
    drive colons, null bytes, trailing dots/spaces).
    """
    if "\\" in raw:
        raise SkillPackageError(f"backslash paths are not allowed: {raw!r}")
    is_dir = raw.endswith("/")
    name = raw[:-1] if is_dir else raw
    if not name:
        raise SkillPackageError(f"empty entry path: {raw!r}")
    parts = name.split("/")
    for part in parts:
        try:
            _require_plain_component(part, "zip entry path", MAX_COMPONENT_LENGTH)
        except ValueError as exc:
            raise SkillPackageError(f"unsafe entry path {raw!r}: {exc}") from exc
    return "/".join(parts), is_dir


def _read_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    """Read one entry, enforcing the per-entry cap on ACTUAL bytes.

    Declared sizes can lie; the bounded read is the real zip-bomb guard.
    """
    chunks: list[bytes] = []
    size = 0
    try:
        with zf.open(info) as stream:
            while chunk := stream.read(_READ_CHUNK):
                size += len(chunk)
                if size > MAX_ENTRY_BYTES:
                    raise SkillPackageError(
                        f"entry exceeds {MAX_ENTRY_BYTES} uncompressed bytes: {info.filename!r}"
                    )
                chunks.append(chunk)
    except SkillPackageError:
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
        # Corrupt streams surface here: a bogus EOCD central-dir offset gives a
        # negative-seek ValueError, a corrupt BZIP2 stream an OSError, etc.
        raise SkillPackageError(f"cannot read zip entry {info.filename!r}: {exc}") from exc
    return b"".join(chunks)


def validate_skill_zip(data: bytes) -> SkillPackage:
    """Validate an untrusted skill zip and return its metadata.

    Raises :class:`SkillPackageTooLarge` when the compressed bytes exceed the
    upload cap, and :class:`SkillPackageError` for every other violation.
    """
    if len(data) > MAX_COMPRESSED_BYTES:
        raise SkillPackageTooLarge(f"skill zip exceeds {MAX_COMPRESSED_BYTES} compressed bytes")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        NotImplementedError,
        ValueError,
        OSError,
    ) as exc:
        # Structurally corrupt archives surface here: an unsupported extract
        # version (NotImplementedError), a bad filename encoding flag
        # (UnicodeDecodeError ⊂ ValueError), truncated headers (OSError), etc.
        raise SkillPackageError("not a valid zip archive") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ENTRIES:
            raise SkillPackageError(f"skill zip exceeds {MAX_ENTRIES} entries")

        files: dict[str, zipfile.ZipInfo] = {}
        dirs: set[str] = set()
        seen: set[str] = set()
        declared_total = 0
        for info in infos:
            normalized, is_dir = _validate_entry_name(info.filename)
            if normalized in seen:
                raise SkillPackageError(f"duplicate zip entry: {info.filename!r}")
            seen.add(normalized)
            if len(normalized) > MAX_PATH_LENGTH:
                raise SkillPackageError(
                    f"entry path exceeds {MAX_PATH_LENGTH} characters: {info.filename!r}"
                )
            mode = _entry_mode(info)
            if stat.S_ISLNK(mode):
                raise SkillPackageError(f"symlink entries are not allowed: {info.filename!r}")
            # Some tools store permission bits without file-type bits; only
            # reject when a type is declared and it is not a file or directory.
            if stat.S_IFMT(mode) and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise SkillPackageError(f"unsupported entry type: {info.filename!r}")
            if is_dir:
                dirs.add(normalized)
                continue
            if info.file_size > MAX_ENTRY_BYTES:
                raise SkillPackageError(
                    f"entry exceeds {MAX_ENTRY_BYTES} uncompressed bytes: {info.filename!r}"
                )
            declared_total += info.file_size
            if declared_total > MAX_UNCOMPRESSED_BYTES:
                raise SkillPackageError(
                    f"skill zip exceeds {MAX_UNCOMPRESSED_BYTES} total uncompressed bytes"
                )
            files[normalized] = info

        # A file cannot also serve as a directory: reject any entry that has a
        # file as an ancestor (e.g. entries "a" and "a/b" pass the per-component
        # checks but collide at extraction with FileExistsError/NotADirectoryError).
        for path in seen:
            parts = path.split("/")
            for depth in range(1, len(parts)):
                if "/".join(parts[:depth]) in files:
                    raise SkillPackageError(f"path collision (file used as directory): {path!r}")

        # Skill root: archive root, or a single top-level directory.
        if SKILL_MANIFEST in files:
            root_prefix = ""
        else:
            tops = {path.split("/", 1)[0] for path in seen}
            candidate = f"{next(iter(tops))}/{SKILL_MANIFEST}" if len(tops) == 1 else ""
            if candidate and candidate in files:
                root_prefix = candidate[: -len(SKILL_MANIFEST)]
            else:
                raise SkillPackageError(
                    "SKILL.md must be at the archive root or in a single top-level directory"
                )

        # Read every file entry with bounded reads (actual-size bomb guard);
        # keep only the manifest and the requirements text.
        actual_total = 0
        manifest_bytes = b""
        requirements_text = ""
        for normalized, info in files.items():
            payload = _read_bounded(zf, info)
            actual_total += len(payload)
            if actual_total > MAX_UNCOMPRESSED_BYTES:
                raise SkillPackageError(
                    f"skill zip exceeds {MAX_UNCOMPRESSED_BYTES} total uncompressed bytes"
                )
            if normalized == root_prefix + SKILL_MANIFEST:
                manifest_bytes = payload
            elif normalized == root_prefix + REQUIREMENTS_FILE:
                try:
                    requirements_text = payload.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise SkillPackageError("requirements.txt must be UTF-8") from exc

        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise SkillPackageError(f"SKILL.md exceeds {MAX_MANIFEST_BYTES} bytes")
        try:
            meta = validate_skill_markdown(manifest_bytes.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise SkillPackageError("invalid SKILL.md: must be UTF-8") from exc
        except ValueError as exc:
            # validate_skill_markdown translates YAML/RecursionError to ValueError.
            raise SkillPackageError(f"invalid SKILL.md: {exc}") from exc

        entries: list[SkillPackageEntry] = []
        for normalized, info in files.items():
            entries.append(
                SkillPackageEntry(
                    path=normalized[len(root_prefix) :],
                    is_dir=False,
                    executable=bool(_entry_mode(info) & 0o111),
                    archive_name=info.filename,
                )
            )
        for normalized in dirs:
            relative = normalized[len(root_prefix) :]
            if relative:
                entries.append(
                    SkillPackageEntry(
                        path=relative,
                        is_dir=True,
                        executable=False,
                        archive_name=normalized + "/",
                    )
                )
        entries.sort(key=lambda entry: entry.path)

    return SkillPackage(
        name=meta["name"],
        description=meta["description"],
        requirements_text=requirements_text,
        root_prefix=root_prefix,
        entries=tuple(entries),
        zip_data=data,
    )


def _chmod(path: Path, mode: int) -> None:
    # Best-effort: on Windows os.chmod only toggles the read-only flag, so the
    # POSIX modes are enforced on the Linux host that serves the containers.
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def store_skill_package(
    root: Path, skill_id: uuid.UUID, version: str, package: SkillPackage
) -> Path:
    """Extract a validated package to ``<root>/<skill_id>/<version>/``.

    The target directory must not already exist (a version bump never
    overwrites a stored package); that ``mkdir`` runs before extraction, so a
    pre-existing target raises ``FileExistsError`` with nothing to clean up.
    On any extraction failure the partial tree is removed. Returns the storage
    directory; compute its content hash with :func:`skill_tree_checksum`.
    """
    target = root / str(skill_id) / validate_version(version)
    target.mkdir(parents=True, exist_ok=False)
    try:
        total = 0
        with zipfile.ZipFile(io.BytesIO(package.zip_data)) as zf:
            for entry in package.entries:
                dest = target.joinpath(*entry.path.split("/"))
                if entry.is_dir:
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with zf.open(entry.archive_name) as src, dest.open("wb") as out:
                    while chunk := src.read(_READ_CHUNK):
                        written += len(chunk)
                        total += len(chunk)
                        # Defence in depth: validate_skill_zip already proved
                        # these bounds, but store never trusts its input.
                        if written > MAX_ENTRY_BYTES or total > MAX_UNCOMPRESSED_BYTES:
                            raise SkillPackageError("skill zip exceeds the uncompressed size caps")
                        out.write(chunk)
                _chmod(dest, 0o755 if entry.executable else 0o644)
        for dirpath, _dirnames, _filenames in os.walk(target):
            _chmod(Path(dirpath), 0o755)
    except OSError as exc:
        # Defence in depth: validation rejects collisions and over-long paths,
        # but any residual filesystem failure must surface as a 400, not a 500.
        shutil.rmtree(target, ignore_errors=True)
        raise SkillPackageError(f"cannot extract skill package: {exc}") from exc
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return target


def skill_tree_checksum(root: Path) -> str:
    """SHA-256 over the sorted extracted tree: relative paths + file bytes.

    Each record is length-prefixed (path length, path, byte length, bytes) so
    the hash is unambiguous, and only file content is hashed -- zip metadata
    (timestamps, compression, ordering) never affects it. Empty directories
    are intentionally excluded: they carry no content, so adding or removing
    an empty dir does not change the checksum.
    """
    digest = hashlib.sha256()
    files = sorted(
        (path.relative_to(root).as_posix(), path) for path in root.rglob("*") if path.is_file()
    )
    for relative, path in files:
        rel_bytes = relative.encode("utf-8")
        digest.update(len(rel_bytes).to_bytes(8, "big"))
        digest.update(rel_bytes)
        digest.update(path.stat().st_size.to_bytes(8, "big"))
        with path.open("rb") as stream:
            while chunk := stream.read(_READ_CHUNK):
                digest.update(chunk)
    return digest.hexdigest()
