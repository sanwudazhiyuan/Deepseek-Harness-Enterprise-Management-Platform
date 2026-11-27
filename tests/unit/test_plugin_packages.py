"""Unit tests for plugin bundle fetch, extraction safety, manifest gate, storage.

No network: registry fetches run against an ``httpx.MockTransport``. Tar
fixtures are built in memory; hostile members (traversal, symlinks, hardlinks,
devices, PAX overrides) are constructed directly so the guards are exercised
against real archive bytes, not mocks of the parser.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import io
import json
import os
import tarfile
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.services import plugin_packages
from platform_api.services.plugin_packages import (
    PluginBundle,
    PluginFetchError,
    PluginPackageError,
    PluginPackageTooLarge,
    acquire_plugin,
    discard_plugin_artifact_temp,
    extract_and_validate,
    fetch_registry,
    normalize_registry_url,
    plugin_artifact_path,
    plugin_artifact_temp_path,
    plugin_package_dir,
    plugin_root,
    promote_plugin_artifact,
    read_plugin_manifest,
    read_stored_manifest,
    safe_registry_url,
    store_plugin_bundle,
    validate_package_name,
    validate_plugin_version,
    write_plugin_artifact_temp,
)
from platform_api.services.skill_packages import skill_tree_checksum
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.models import AuditEvent, Plugin
from platform_core.timeutil import utcnow

REGISTRY = "https://registry.example.com"
PACKAGE = "@acme/dsh-plugin-demo"
VERSION = "1.0.0"
TARBALL_URL = f"{REGISTRY}/@acme/dsh-plugin-demo/-/dsh-plugin-demo-1.0.0.tgz"

MANIFEST: dict[str, Any] = {
    "name": PACKAGE,
    "version": VERSION,
    "main": "lib/index.js",
    "exports": {".": "./lib/index.js", "./client": "./lib/client.js"},
    "dsh": {
        "client": {"platform": "web", "inject": []},
        "bundle": {"patch": "./cordis.patch.yml"},
    },
}


def _tgz(entries: list[tuple[str, bytes | None, bytes, int]]) -> bytes:
    """Build a gzip tar from (name, payload, type, mode) tuples.

    ``payload`` is None for non-regular members. Names are assigned on the
    TarInfo directly so tarfile cannot sanitise hostile names.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, payload, kind, mode in entries:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.mode = mode
            if kind == tarfile.SYMTYPE or kind == tarfile.LNKTYPE:
                info.linkname = "package/lib/index.js"
            if payload is None:
                tf.addfile(info)
            else:
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class _CountingBytesIO(io.BytesIO):
    """BytesIO that counts bytes actually handed to tarfile/gzip."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.consumed = 0

    def read(self, size: int = -1) -> bytes:
        chunk = super().read(size)
        self.consumed += len(chunk)
        return chunk

    def readinto(self, buffer: Any) -> int:  # type: ignore[override]
        count = super().readinto(buffer)
        self.consumed += count
        return count


def _plugin_entries(
    manifest: dict[str, Any] | None = None, extra: list[tuple[str, bytes | None, bytes, int]] = ()
) -> list[tuple[str, bytes | None, bytes, int]]:
    declared = MANIFEST if manifest is None else manifest
    return [
        ("package/", None, tarfile.DIRTYPE, 0o755),
        ("package/package.json", json.dumps(declared).encode(), tarfile.REGTYPE, 0o644),
        ("package/lib/index.js", b"// host bundle\n", tarfile.REGTYPE, 0o644),
        ("package/lib/client.js", b"// client bundle\n", tarfile.REGTYPE, 0o644),
        ("package/cordis.patch.yml", b"insert: []\n", tarfile.REGTYPE, 0o644),
        *extra,
    ]


def _plugin_tgz(manifest: dict[str, Any] | None = None) -> bytes:
    return _tgz(_plugin_entries(manifest))


def _pax_body_bomb(body_size: int) -> bytes:
    """A tgz whose PAX extended-header body is huge but compresses tiny.

    ``tarfile`` reads this body with an unbounded ``read`` while parsing, so it
    is the pre-member allocation a decompressed-stream budget must stop.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo("package/package.json")
        info.type = tarfile.REGTYPE
        info.mode = 0o644
        info.pax_headers = {"path": "package/" + "a" * body_size}
        info.size = 2
        tf.addfile(info, io.BytesIO(b"{}"))
    return buf.getvalue()


def _sri(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def _packument(
    tgz: bytes,
    *,
    version: str = VERSION,
    integrity: str | None = None,
    tarball: str = TARBALL_URL,
) -> dict[str, Any]:
    return {
        "versions": {
            version: {
                "dist": {
                    "tarball": tarball,
                    "integrity": _sri(tgz) if integrity is None else integrity,
                }
            }
        }
    }


def _registry_client(
    tgz: bytes,
    packument: dict[str, Any] | None = None,
    *,
    tarball_status: int = 200,
    packument_status: int = 200,
    seen: list[httpx.Request] | None = None,
    tarball_headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    document = _packument(tgz) if packument is None else packument

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path.endswith(".tgz"):
            return httpx.Response(
                tarball_status, stream=httpx.ByteStream(tgz), headers=tarball_headers or {}
            )
        return httpx.Response(packument_status, json=document)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestValidatePackageName:
    def test_accepts_plain_and_scoped(self):
        assert validate_package_name("dsh-plugin") == "dsh-plugin"
        assert validate_package_name("@acme/dsh-plugin") == "@acme/dsh-plugin"

    @pytest.mark.parametrize(
        "name",
        [
            "",
            "a/b",
            "@acme",
            "@acme/a/b",
            "@acme/..",
            "@../x",
            "../evil",
            "..",
            "a\\b",
            "name.",
            ".hidden",
            "_leading",
            "@acme/.hidden",
            "@acme/_leading",
            "@/name",
            "a" * 215,
            "a:b",
            "a\x00b",
        ],
    )
    def test_rejects_unsafe_names(self, name: str):
        with pytest.raises(PluginPackageError):
            validate_package_name(name)


class TestValidatePluginVersion:
    """A version is also a path component inside the package directory."""

    def test_accepts_a_normal_semver(self):
        assert validate_plugin_version("1.2.3-rc.1") == "1.2.3-rc.1"

    @pytest.mark.parametrize("version", [".staging", ".uploads", ".git", ".hidden"])
    def test_rejects_the_scratch_namespace(self, version: str):
        # `.uploads` would place the stored tree exactly at the artifact-temp
        # path, which the next attempt reaps; `.staging` would loop forever.
        with pytest.raises(PluginPackageError):
            validate_plugin_version(version)

    def test_manifest_version_cannot_be_a_scratch_directory_name(self):
        data = _plugin_tgz({**MANIFEST, "version": ".uploads"})
        with pytest.raises(PluginPackageError):
            read_plugin_manifest(data)


class TestExtractAndValidate:
    def test_valid_bundle(self):
        data = _plugin_tgz()
        bundle = extract_and_validate(data)
        assert isinstance(bundle, PluginBundle)
        assert bundle.package_name == PACKAGE
        assert bundle.version == VERSION
        assert bundle.bundle_entry == "lib/index.js"
        assert bundle.tgz_data == data
        paths = {entry.path for entry in bundle.entries if not entry.is_dir}
        assert paths == {"package.json", "lib/index.js", "lib/client.js", "cordis.patch.yml"}
        assert all(not entry.path.startswith("package/") for entry in bundle.entries)

    def test_not_a_tar_gzip(self):
        with pytest.raises(PluginPackageError, match="gzip tar"):
            extract_and_validate(b"this is not an archive")

    def test_missing_manifest(self):
        entries = [e for e in _plugin_entries() if e[0] != "package/package.json"]
        with pytest.raises(PluginPackageError, match="package.json"):
            extract_and_validate(_tgz(entries))

    def test_plain_npm_package_is_rejected(self):
        manifest = {"name": PACKAGE, "version": VERSION, "main": "lib/index.js"}
        with pytest.raises(PluginPackageError, match="dsh"):
            extract_and_validate(_plugin_tgz(manifest))

    def test_dsh_must_be_a_mapping_with_client_or_bundle(self):
        for dsh in ("web", [], {"client": "web"}, {"other": {}}):
            manifest = {**MANIFEST, "dsh": dsh}
            with pytest.raises(PluginPackageError, match="dsh"):
                extract_and_validate(_plugin_tgz(manifest))

    def test_client_platform_must_be_web(self):
        manifest = {**MANIFEST, "dsh": {"client": {"platform": "desktop"}}}
        with pytest.raises(PluginPackageError, match="platform"):
            extract_and_validate(_plugin_tgz(manifest))

    def test_client_requires_exports_client_file(self):
        manifest = {
            **MANIFEST,
            "exports": {".": "./lib/index.js"},
        }
        with pytest.raises(PluginPackageError, match="./client"):
            extract_and_validate(_plugin_tgz(manifest))

    def test_dependencies_map_allowed_when_bundle_is_self_contained(self):
        # The spec only forbids external node_modules; esbuild-bundled plugins
        # legitimately keep their dependency list in package.json.
        manifest = {**MANIFEST, "dependencies": {"lodash": "^4.0.0"}}
        bundle = extract_and_validate(_plugin_tgz(manifest))
        assert bundle.bundle_entry == "lib/index.js"

    def test_client_only_plugin_rejected_with_explicit_message(self):
        # Declared dsh.client, but no host bundle resolves anywhere.
        manifest = {
            "name": PACKAGE,
            "version": VERSION,
            "exports": {"./client": "./lib/client.js"},
            "dsh": {"client": {"platform": "web"}},
        }
        entries = [
            ("package/", None, tarfile.DIRTYPE, 0o755),
            ("package/package.json", json.dumps(manifest).encode(), tarfile.REGTYPE, 0o644),
            ("package/lib/client.js", b"// client\n", tarfile.REGTYPE, 0o644),
        ]
        with pytest.raises(PluginPackageError, match="client-only plugins are not supported yet"):
            extract_and_validate(_tgz(entries))

    def test_node_modules_rejected(self):
        extra = [("package/node_modules/lodash/index.js", b"{}", tarfile.REGTYPE, 0o644)]
        with pytest.raises(PluginPackageError, match="node_modules"):
            extract_and_validate(_tgz(_plugin_entries(extra=extra)))

    def test_bundle_patch_must_reference_bundled_files(self):
        manifest = {**MANIFEST, "dsh": {"bundle": {"patch": "./missing.yml"}}}
        with pytest.raises(PluginPackageError, match="patch"):
            extract_and_validate(_plugin_tgz(manifest))

    def test_bundle_entry_prefers_exports_over_main(self):
        manifest = {
            **MANIFEST,
            "main": "lib/other.js",
            "exports": {".": "./lib/index.js", "./client": "./lib/client.js"},
        }
        bundle = extract_and_validate(_plugin_tgz(manifest))
        assert bundle.bundle_entry == "lib/index.js"

    def test_bundle_entry_conditional_exports(self):
        manifest = {
            **MANIFEST,
            "exports": {
                ".": {"default": "./lib/index.js"},
                "./client": "./lib/client.js",
            },
        }
        assert extract_and_validate(_plugin_tgz(manifest)).bundle_entry == "lib/index.js"

    def test_bundle_entry_falls_back_to_main(self):
        manifest = {**MANIFEST, "exports": {"./client": "./lib/client.js"}}
        assert extract_and_validate(_plugin_tgz(manifest)).bundle_entry == "lib/index.js"

    def test_bundle_entry_falls_back_to_lib_index(self):
        manifest = {
            "name": PACKAGE,
            "version": VERSION,
            "exports": {"./client": "./lib/client.js"},
            "dsh": MANIFEST["dsh"],
        }
        assert extract_and_validate(_plugin_tgz(manifest)).bundle_entry == "lib/index.js"

    def test_bundle_entry_must_exist(self):
        manifest = {**MANIFEST, "exports": {".": "./lib/ghost.js", "./client": "./lib/client.js"}}
        with pytest.raises(PluginPackageError, match="bundle_entry"):
            extract_and_validate(_plugin_tgz(manifest))

    def test_manifest_must_be_utf8_json(self):
        entries = [
            ("package/package.json", b"\xff\xfe{}", tarfile.REGTYPE, 0o644),
            ("package/lib/index.js", b"x", tarfile.REGTYPE, 0o644),
        ]
        with pytest.raises(PluginPackageError, match="package.json"):
            extract_and_validate(_tgz(entries))

    def test_manifest_name_and_version_validated(self):
        for field, value in (("name", "../evil"), ("version", "1.0/0")):
            manifest = {**MANIFEST, field: value}
            with pytest.raises(PluginPackageError):
                extract_and_validate(_plugin_tgz(manifest))

    @pytest.mark.parametrize(
        "name",
        ["../evil", "/etc/passwd", "package/../../evil", "package\\evil", "outside/file"],
    )
    def test_hostile_paths_rejected(self, name: str):
        extra = [(name, b"payload", tarfile.REGTYPE, 0o644)]
        with pytest.raises(PluginPackageError):
            extract_and_validate(_tgz(_plugin_entries(extra=extra)))

    @pytest.mark.parametrize(
        "kind",
        [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE],
    )
    def test_non_regular_members_rejected(self, kind: bytes):
        extra = [("package/lib/link", None, kind, 0o777)]
        with pytest.raises(PluginPackageError, match="entry type"):
            extract_and_validate(_tgz(_plugin_entries(extra=extra)))

    def test_gnu_sparse_rejected(self):
        extra = [("package/lib/sparse", b"payload", tarfile.GNUTYPE_SPARSE, 0o644)]
        with pytest.raises(PluginPackageError, match="entry type"):
            extract_and_validate(_tgz(_plugin_entries(extra=extra)))

    def test_pax_path_override_rejected(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
            for name, payload, kind, mode in _plugin_entries():
                info = tarfile.TarInfo(name)
                info.type = kind
                info.mode = mode
                if payload is None:
                    tf.addfile(info)
                else:
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
            evil = tarfile.TarInfo("package/innocent.txt")
            evil.pax_headers = {"path": "package/../../evil.txt"}
            evil.size = 3
            tf.addfile(evil, io.BytesIO(b"abc"))
        with pytest.raises(PluginPackageError):
            extract_and_validate(buf.getvalue())

    def test_pax_size_override_capped(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_ENTRY_BYTES", 10)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
            for name, payload, kind, mode in _plugin_entries():
                info = tarfile.TarInfo(name)
                info.type = kind
                info.mode = mode
                if payload is None:
                    tf.addfile(info)
                else:
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
            big = tarfile.TarInfo("package/big.bin")
            big.pax_headers = {"size": "999999999"}
            big.size = 3
            tf.addfile(big, io.BytesIO(b"abc"))
        with pytest.raises(PluginPackageError):
            extract_and_validate(buf.getvalue())

    def test_duplicate_entry_rejected(self):
        extra = [("package/lib/index.js", b"again", tarfile.REGTYPE, 0o644)]
        with pytest.raises(PluginPackageError, match="duplicate"):
            extract_and_validate(_tgz(_plugin_entries(extra=extra)))

    def test_regular_file_named_package_rejected(self):
        # A lone regular file named exactly "package" (no trailing slash, no
        # directory marker) must not extract to the storage root itself.
        data = _tgz([("package", b"not a directory", tarfile.REGTYPE, 0o644)])
        with pytest.raises(PluginPackageError, match="package/"):
            extract_and_validate(data)

    def test_file_dir_collision_rejected(self):
        extra = [("package/lib/index.js/child", b"x", tarfile.REGTYPE, 0o644)]
        with pytest.raises(PluginPackageError, match="collision"):
            extract_and_validate(_tgz(_plugin_entries(extra=extra)))

    def test_compressed_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_COMPRESSED_BYTES", 10)
        with pytest.raises(PluginPackageTooLarge):
            extract_and_validate(_plugin_tgz())

    def test_entry_count_cap_streams_and_stops_before_tail(self, monkeypatch: pytest.MonkeyPatch):
        # The cap must fire BEFORE later members are materialised. The 4 MiB
        # incompressible tail is only reached if the iterator keeps going, so
        # the counting reader proves the trailing bytes were never read.
        monkeypatch.setattr(plugin_packages, "MAX_ENTRIES", 4)
        tail = ("package/tail.bin", os.urandom(4 * 1024 * 1024), tarfile.REGTYPE, 0o644)
        data = _tgz(_plugin_entries(extra=[tail]))
        stream = _CountingBytesIO(data)
        with pytest.raises(PluginPackageError, match="entries"):
            plugin_packages._extract_archive(stream, data)
        assert stream.consumed < len(data) - 1024 * 1024

    def test_per_entry_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_ENTRY_BYTES", 4)
        with pytest.raises(PluginPackageError, match="uncompressed"):
            extract_and_validate(_plugin_tgz())

    def test_total_uncompressed_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_UNCOMPRESSED_BYTES", 20)
        with pytest.raises(PluginPackageError, match="uncompressed"):
            extract_and_validate(_plugin_tgz())

    def test_path_length_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_PATH_LENGTH", 12)
        with pytest.raises(PluginPackageError, match="path"):
            extract_and_validate(_plugin_tgz())

    def test_pax_extended_header_body_is_bounded(self, monkeypatch: pytest.MonkeyPatch):
        # The extended-header body is read while parsing, before any member
        # cap can fire; the decompressed-stream budget must stop it.
        monkeypatch.setattr(plugin_packages, "MAX_TAR_STREAM_BYTES", 64 * 1024)
        data = _pax_body_bomb(4 * 1024 * 1024)
        # Small compressed: the compressed cap alone would not bound the body.
        assert len(data) < 256 * 1024
        with pytest.raises(PluginPackageError, match="decompressed stream"):
            extract_and_validate(data)

    def test_budget_reader_clamps_the_request_size(self):
        # The parser must never be handed a slice larger than the remaining
        # budget (+1 to detect the crossing), so a huge declared PAX body
        # cannot become a huge allocation.
        raw = io.BytesIO(b"x" * 1000)
        stream = plugin_packages._BoundedTarStream(raw, 100)
        with pytest.raises(PluginPackageError, match="decompressed stream"):
            stream.read(-1)
        assert raw.tell() == 101


class TestStreamBudget:
    def test_accounts_for_padded_pax_bodies(self):
        # Finding 7: the old 512 + MAX_PATH_LENGTH allowance undercounted a
        # PAX path record's padded body plus the extended-header block. Pin the
        # real worst-case accounting so a revert fails here.
        record = 6 + 1 + len("path=") + plugin_packages.MAX_PATH_LENGTH + 1
        padded_body = ((record + 511) // 512) * 512
        overhead = 3 * 512 + padded_body
        assert overhead > 512 + plugin_packages.MAX_PATH_LENGTH
        assert plugin_packages._PER_ENTRY_STREAM_OVERHEAD == overhead
        assert plugin_packages.MAX_TAR_STREAM_BYTES == (
            plugin_packages.MAX_UNCOMPRESSED_BYTES
            + plugin_packages.MAX_ENTRIES * overhead
            + 1024 * 1024
        )


class TestStorePluginBundle:
    def test_scoped_storage_nesting_does_not_retain_the_tarball(self, tmp_path: Path):
        data = _plugin_tgz()
        bundle = extract_and_validate(data)
        target = store_plugin_bundle(tmp_path, PACKAGE, VERSION, bundle)
        assert target == tmp_path / "@acme" / "dsh-plugin-demo" / VERSION
        assert (target / "lib" / "index.js").read_bytes() == b"// host bundle\n"
        assert (target / "package.json").is_file()
        # Decision A: store no longer retains a registry tarball; only the
        # upload request writes the sole copy to the canonical path.
        assert not plugin_artifact_path(tmp_path, PACKAGE, VERSION).exists()
        # The artifact must never be inside the tree either.
        assert not (target / f"{VERSION}.tgz").exists()
        assert not (tmp_path / "@acme" / "dsh-plugin-demo" / ".staging").exists()

    def test_plain_name_storage(self, tmp_path: Path):
        manifest = {**MANIFEST, "name": "dsh-plugin"}
        bundle = extract_and_validate(_plugin_tgz(manifest))
        target = store_plugin_bundle(tmp_path, "dsh-plugin", VERSION, bundle)
        assert target == tmp_path / "dsh-plugin" / VERSION

    def test_existing_target_rejected(self, tmp_path: Path):
        bundle = extract_and_validate(_plugin_tgz())
        store_plugin_bundle(tmp_path, PACKAGE, VERSION, bundle)
        with pytest.raises(PluginPackageError, match="already"):
            store_plugin_bundle(tmp_path, PACKAGE, VERSION, bundle)

    def test_preexisting_artifact_is_left_alone(self, tmp_path: Path):
        # The upload request owns the canonical artifact; store must neither
        # rewrite nor reject it (decision A).
        bundle = extract_and_validate(_plugin_tgz())
        package_dir = tmp_path / "@acme" / "dsh-plugin-demo"
        package_dir.mkdir(parents=True)
        artifact = package_dir / f"{VERSION}.tgz"
        artifact.write_bytes(b"upload-owned bytes")
        target = store_plugin_bundle(tmp_path, PACKAGE, VERSION, bundle)
        assert target == package_dir / VERSION
        assert artifact.read_bytes() == b"upload-owned bytes"

    def test_failure_cleans_staging_and_tree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        bundle = extract_and_validate(_plugin_tgz())

        def boom(self: tarfile.TarFile, member: tarfile.TarInfo | str) -> Any:
            raise OSError("disk full")

        monkeypatch.setattr(tarfile.TarFile, "extractfile", boom)
        with pytest.raises(PluginPackageError, match="cannot extract"):
            store_plugin_bundle(tmp_path, PACKAGE, VERSION, bundle)
        package_dir = tmp_path / "@acme" / "dsh-plugin-demo"
        assert not (package_dir / VERSION).exists()
        assert not (package_dir / ".staging").exists()

    def test_preexisting_upload_artifact_survives_store(self, tmp_path: Path):
        data = _plugin_tgz()
        bundle = extract_and_validate(data)
        root = tmp_path
        temp = plugin_artifact_temp_path(root, PACKAGE, VERSION)
        write_plugin_artifact_temp(temp, data)
        artifact = promote_plugin_artifact(temp, plugin_artifact_path(root, PACKAGE, VERSION))
        target = store_plugin_bundle(root, PACKAGE, VERSION, bundle)
        assert target == plugin_package_dir(root, PACKAGE) / VERSION
        assert artifact.read_bytes() == data

    def test_reverse_path_order_is_a_single_forward_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # The fixture's archive order (manifest, lib/index, lib/client, patch)
        # is the reverse of path order, so the old path-sorted walk seeks
        # backward through GzipFile, rewinding the decompressor to offset 0
        # and re-decompressing the archive.
        bundle = extract_and_validate(_plugin_tgz())
        archive_order = [entry.path for entry in bundle.entries if not entry.is_dir]
        assert archive_order != sorted(archive_order)

        class _SeekCountingGzip(gzip.GzipFile):
            absolute_seeks = 0
            backward_seeks = 0
            high_water = 0

            def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
                # GzipFile.offset is not maintained in read mode (Python 3.12
                # delegates to the buffer), so track absolute (SEEK_SET)
                # positions: any target below the high-water mark means the
                # decompressor had to rewind and re-decompress.
                position = super().seek(offset, whence)
                if whence == io.SEEK_SET:
                    type(self).absolute_seeks += 1
                    if position < type(self).high_water:
                        type(self).backward_seeks += 1
                    type(self).high_water = max(type(self).high_water, position)
                return position

        monkeypatch.setattr(plugin_packages.gzip, "GzipFile", _SeekCountingGzip)
        store_plugin_bundle(tmp_path, PACKAGE, VERSION, bundle)
        assert _SeekCountingGzip.backward_seeks == 0

    def test_checksum_stable_across_repacks(self, tmp_path: Path):
        first = extract_and_validate(_plugin_tgz())
        # Same content, different member order and mtimes.
        entries = list(reversed(_plugin_entries()))
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, payload, kind, mode in entries:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.mode = mode
                info.mtime = 12345
                if payload is None:
                    tf.addfile(info)
                else:
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
        second = extract_and_validate(buf.getvalue())
        assert first.tgz_data != second.tgz_data
        target_a = store_plugin_bundle(tmp_path, PACKAGE, "1.0.0", first)
        target_b = store_plugin_bundle(tmp_path, PACKAGE, "2.0.0", second)
        assert skill_tree_checksum(target_a) == skill_tree_checksum(target_b)
        assert len(skill_tree_checksum(target_a)) == 64


class TestUploadArtifactTemp:
    """Decision B: per-request temps, promoted only after a row commits."""

    def test_concurrent_retains_never_share_or_clobber_a_file(self, tmp_path: Path):
        first = plugin_artifact_temp_path(tmp_path, PACKAGE, VERSION)
        second = plugin_artifact_temp_path(tmp_path, PACKAGE, VERSION)
        assert first != second
        write_plugin_artifact_temp(first, b"first request bytes")
        write_plugin_artifact_temp(second, b"second request bytes")
        assert first.read_bytes() == b"first request bytes"
        assert second.read_bytes() == b"second request bytes"
        # The loser cleans up only its own temp.
        discard_plugin_artifact_temp(first)
        assert not first.exists()
        assert second.read_bytes() == b"second request bytes"

    def test_promote_replaces_a_stale_artifact_atomically(self, tmp_path: Path):
        package_dir = plugin_package_dir(tmp_path, PACKAGE)
        package_dir.mkdir(parents=True)
        target = plugin_artifact_path(tmp_path, PACKAGE, VERSION)
        target.write_bytes(b"stale bytes from a crashed request")
        temp = plugin_artifact_temp_path(tmp_path, PACKAGE, VERSION)
        write_plugin_artifact_temp(temp, b"fresh bytes")
        promoted = promote_plugin_artifact(temp, target)
        assert promoted == target
        assert target.read_bytes() == b"fresh bytes"
        assert not temp.exists()

    def test_discard_prunes_the_empty_temp_directory(self, tmp_path: Path):
        temp = plugin_artifact_temp_path(tmp_path, PACKAGE, VERSION)
        write_plugin_artifact_temp(temp, b"bytes")
        discard_plugin_artifact_temp(temp)
        assert not plugin_package_dir(tmp_path, PACKAGE).exists()


class TestNormalizeRegistryUrl:
    def test_strips_trailing_slash(self):
        assert normalize_registry_url(f"{REGISTRY}/") == REGISTRY

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://registry.example.com",
            "registry.example.com",
            "https://user:pass@registry.example.com",
            "https://registry.example.com?token=abc",
            "https://registry.example.com#frag",
            "",
            # urlsplit itself raises ValueError: must be a 4xx, not a 500.
            "http://[::1",
            # parts.port raises ValueError for a non-numeric port.
            "https://h:abc",
        ],
    )
    def test_rejects_unsafe_urls(self, url: str):
        with pytest.raises(PluginPackageError):
            normalize_registry_url(url)

    def test_safe_registry_url_redacts_userinfo_and_query(self):
        assert (
            safe_registry_url("https://user:pass@registry.example.com/base?token=abc#f")
            == "https://registry.example.com/base"
        )
        assert safe_registry_url(None) == ""
        assert safe_registry_url("http://[::1") == ""


class TestFetchRegistry:
    async def test_fetch_verifies_integrity_and_sends_bearer(self):
        tgz = _plugin_tgz()
        seen: list[httpx.Request] = []
        async with _registry_client(tgz, seen=seen) as client:
            data = await fetch_registry(client, PACKAGE, VERSION, REGISTRY, "secret-token")
        assert data == tgz
        packument_request, tarball_request = seen
        assert packument_request.url.raw_path == b"/@acme%2Fdsh-plugin-demo"
        assert packument_request.headers["Accept"] == "application/vnd.npm.install-v1+json"
        assert packument_request.headers["Authorization"] == "Bearer secret-token"
        assert tarball_request.headers["Authorization"] == "Bearer secret-token"

    async def test_token_not_sent_to_cross_origin_tarball(self):
        tgz = _plugin_tgz()
        seen: list[httpx.Request] = []
        packument = _packument(tgz, tarball="https://cdn.elsewhere.com/pkg.tgz")

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.host == "cdn.elsewhere.com":
                return httpx.Response(200, content=tgz)
            return httpx.Response(200, json=packument)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await fetch_registry(client, PACKAGE, VERSION, REGISTRY, "secret-token")
        assert "Authorization" not in seen[1].headers

    async def test_tarball_redirect_followed_and_token_stripped(self):
        tgz = _plugin_tgz()
        seen: list[httpx.Request] = []
        packument = _packument(tgz, tarball=f"{REGISTRY}/pkg.tgz")

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.host == "cdn.elsewhere.com":
                return httpx.Response(200, content=tgz)
            if request.url.path.endswith(".tgz"):
                return httpx.Response(
                    302, headers={"Location": "https://cdn.elsewhere.com/pkg.tgz"}
                )
            return httpx.Response(200, json=packument)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            data = await fetch_registry(client, PACKAGE, VERSION, REGISTRY, "secret-token")
        assert data == tgz
        cdn_request = seen[-1]
        assert cdn_request.url.host == "cdn.elsewhere.com"
        # httpx strips Authorization on cross-origin redirects.
        assert "Authorization" not in cdn_request.headers

    async def test_packument_redirect_to_scheme_downgrade_strips_token(self):
        # Same-host https -> http is a different origin, so httpx must strip
        # Authorization on the packument redirect too (not just the tarball).
        tgz = _plugin_tgz()
        seen: list[httpx.Request] = []
        packument = _packument(tgz, tarball=f"{REGISTRY}/pkg.tgz")

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path.endswith(".tgz"):
                return httpx.Response(200, content=tgz)
            if request.url.scheme == "https":
                return httpx.Response(
                    302, headers={"Location": "http://registry.example.com/packument"}
                )
            return httpx.Response(200, json=packument)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            data = await fetch_registry(client, PACKAGE, VERSION, REGISTRY, "secret-token")
        assert data == tgz
        downgraded = [request for request in seen if request.url.scheme == "http"]
        assert downgraded
        assert all("Authorization" not in request.headers for request in downgraded)

    @pytest.mark.parametrize("tarball", ["https://h:abc/pkg.tgz", "http://[::1/pkg.tgz"])
    async def test_malformed_tarball_url_is_package_error(self, tarball: str):
        tgz = _plugin_tgz()
        packument = _packument(tgz, tarball=tarball)
        async with _registry_client(tgz, packument) as client:
            with pytest.raises(PluginPackageError, match="tarball"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_integrity_mismatch_rejected(self):
        tgz = _plugin_tgz()
        packument = _packument(tgz, integrity=_sri(b"different bytes"))
        async with _registry_client(tgz, packument) as client:
            with pytest.raises(PluginPackageError, match="integrity"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    @pytest.mark.parametrize(
        "integrity",
        ["", "sha256-" + base64.b64encode(hashlib.sha256(b"x").digest()).decode(), "sha512-!!!"],
    )
    async def test_missing_or_unsupported_integrity_rejected(self, integrity: str):
        tgz = _plugin_tgz()
        packument = _packument(tgz, integrity=integrity)
        async with _registry_client(tgz, packument) as client:
            with pytest.raises(PluginPackageError, match="integrity"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_multiple_sri_algorithms_accepted_when_sha512_matches(self):
        tgz = _plugin_tgz()
        sha256 = "sha256-" + base64.b64encode(hashlib.sha256(tgz).digest()).decode()
        packument = _packument(tgz, integrity=f"{sha256} {_sri(tgz)}")
        async with _registry_client(tgz, packument) as client:
            assert await fetch_registry(client, PACKAGE, VERSION, REGISTRY) == tgz

    async def test_unknown_version_rejected(self):
        tgz = _plugin_tgz()
        async with _registry_client(tgz, {"versions": {}}) as client:
            with pytest.raises(PluginPackageError, match="version"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_packument_size_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_PACKUMENT_BYTES", 10)
        tgz = _plugin_tgz()
        async with _registry_client(tgz) as client:
            with pytest.raises(PluginPackageError, match="packument"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_packument_not_json(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"<html>not json</html>")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(PluginPackageError, match="JSON"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_http_error_is_fetch_error(self):
        tgz = _plugin_tgz()
        async with _registry_client(tgz, packument_status=404) as client:
            with pytest.raises(PluginFetchError, match="404"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_transport_error_is_fetch_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(PluginFetchError):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_timeout_is_fetch_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(PluginFetchError, match="timed out"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_streamed_download_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_COMPRESSED_BYTES", 10)
        tgz = _plugin_tgz()
        async with _registry_client(tgz) as client:
            with pytest.raises(PluginPackageTooLarge):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_declared_content_length_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_COMPRESSED_BYTES", 10)
        tgz = _plugin_tgz()
        async with _registry_client(tgz, tarball_headers={"Content-Length": "999999999"}) as client:
            with pytest.raises(PluginPackageTooLarge):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_userinfo_tarball_url_rejected(self):
        tgz = _plugin_tgz()
        packument = _packument(tgz, tarball="https://user:pass@registry.example.com/pkg.tgz")
        async with _registry_client(tgz, packument) as client:
            with pytest.raises(PluginPackageError, match="tarball"):
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY)

    async def test_error_messages_never_leak_token(self):
        tgz = _plugin_tgz()
        packument = _packument(tgz, integrity=_sri(b"other"))
        async with _registry_client(tgz, packument) as client:
            with pytest.raises(PluginPackageError) as excinfo:
                await fetch_registry(client, PACKAGE, VERSION, REGISTRY, "super-secret-token")
        assert "super-secret-token" not in str(excinfo.value)


class TestReadPluginManifest:
    """The upload request's minimal identity peek (full validation is async)."""

    def test_derives_name_version_and_default_display(self):
        name, version, display = read_plugin_manifest(_plugin_tgz())
        assert (name, version) == (PACKAGE, VERSION)
        assert display == "dsh-plugin-demo"

    def test_declared_display_name_wins(self):
        manifest = {**MANIFEST, "displayName": "Demo Plugin"}
        assert read_plugin_manifest(_plugin_tgz(manifest))[2] == "Demo Plugin"

    def test_missing_manifest_rejected(self):
        entries = [e for e in _plugin_entries() if e[0] != "package/package.json"]
        with pytest.raises(PluginPackageError, match="package.json"):
            read_plugin_manifest(_tgz(entries))

    def test_peek_does_not_apply_the_manifest_gate(self):
        # A structurally valid archive with a bad dsh declaration still yields
        # an identity: the failure must surface later as a retryable row.
        manifest = {"name": PACKAGE, "version": VERSION, "main": "lib/index.js"}
        assert read_plugin_manifest(_plugin_tgz(manifest))[0] == PACKAGE

    def test_pax_extended_header_body_is_bounded(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(plugin_packages, "MAX_TAR_STREAM_BYTES", 64 * 1024)
        data = _pax_body_bomb(4 * 1024 * 1024)
        assert len(data) < 256 * 1024
        with pytest.raises(PluginPackageError, match="decompressed stream"):
            read_plugin_manifest(data)

    def test_value_error_is_mapped_to_package_error(self, monkeypatch: pytest.MonkeyPatch):
        # A ValueError (e.g. a gzip negative seek) during parsing must be a
        # PluginPackageError (400), not an unhandled 500.
        class _BoomTar:
            def __enter__(self) -> _BoomTar:
                return self

            def __exit__(self, *exc: object) -> bool:
                return False

            def __iter__(self) -> Any:
                raise ValueError("negative seek offset")

        @contextmanager
        def fake_open(fileobj: Any) -> Any:
            yield _BoomTar()

        monkeypatch.setattr(plugin_packages, "_open_plugin_tar", fake_open)
        with pytest.raises(PluginPackageError, match="gzip tar"):
            read_plugin_manifest(_plugin_tgz())


def _config(tmp_path: Path) -> PlatformConfig:
    return PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=base64.b64encode(b"k" * 32).decode(),
        database_url="sqlite+aiosqlite:///:memory:",
        data_root=tmp_path / "data",
        traefik_dynamic_dir=tmp_path / "traefik",
        row_map_path=tmp_path / "row-map.json",
        admin_password="",
        npm_registry=REGISTRY,
    )


async def _insert_plugin_row(
    session_factory: async_sessionmaker[AsyncSession], **overrides: Any
) -> uuid.UUID:
    values: dict[str, Any] = {
        "package_name": PACKAGE,
        "display_name": "Demo",
        "version": VERSION,
        "source_type": "registry",
        "registry_url": REGISTRY,
        "acquisition_state": "pending",
        "acquisition_stage": "fetch",
        "acquisition_attempts": 1,
    }
    values.update(overrides)
    async with session_factory() as db:
        plugin = Plugin(**values)
        db.add(plugin)
        await db.commit()
        await db.refresh(plugin)
        return plugin.id


async def _reload_plugin(
    session_factory: async_sessionmaker[AsyncSession], plugin_id: uuid.UUID
) -> Plugin:
    async with session_factory() as db:
        plugin = await db.get(Plugin, plugin_id)
        assert plugin is not None
        return plugin


class TestAcquirePlugin:
    """The service B3's background task will call (driven directly here)."""

    async def test_registry_acquisition_stores_bundle_and_audits_fetch(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        tgz = _plugin_tgz()
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        token = "super-secret-token"
        plugin_id = await _insert_plugin_row(
            async_session_factory, registry_token_encrypted=box.encrypt(token)
        )
        async with _registry_client(tgz) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "discover"
        assert plugin.storage_path == f"/opt/dsh-plugins/{PACKAGE}/{VERSION}"
        assert plugin.bundle_entry == "lib/index.js"
        assert len(plugin.checksum) == 64
        assert plugin.error_detail == ""
        assert "[fetch]" in plugin.acquisition_log
        assert "[extract]" in plugin.acquisition_log
        assert "[discover]" in plugin.acquisition_log
        assert token not in plugin.acquisition_log

        root = plugin_root(config.data_root)
        tree = root.joinpath("@acme", "dsh-plugin-demo", VERSION)
        assert (tree / "lib" / "index.js").read_bytes() == b"// host bundle\n"
        # Decision A: a registry tarball is re-fetchable and is NOT retained.
        assert not plugin_artifact_path(root, PACKAGE, VERSION).exists()

        async with async_session_factory() as db:
            audits = (
                (await db.execute(select(AuditEvent).where(AuditEvent.action == "plugin.fetch")))
                .scalars()
                .all()
            )
        assert len(audits) == 1
        assert token not in json.dumps(audits[0].detail)
        assert audits[0].detail["registry"] == REGISTRY

    async def test_upload_acquisition_reads_and_keeps_retained_artifact(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        data = _plugin_tgz()
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        root = plugin_root(config.data_root)
        temp = plugin_artifact_temp_path(root, PACKAGE, VERSION)
        write_plugin_artifact_temp(temp, data)
        promote_plugin_artifact(temp, plugin_artifact_path(root, PACKAGE, VERSION))
        plugin_id = await _insert_plugin_row(
            async_session_factory,
            source_type="upload",
            registry_url=None,
            acquisition_stage="extract",
        )

        def no_network(request: httpx.Request) -> httpx.Response:
            raise AssertionError("upload acquisition must not touch the network")

        async with httpx.AsyncClient(transport=httpx.MockTransport(no_network)) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "discover"
        assert plugin.storage_path == f"/opt/dsh-plugins/{PACKAGE}/{VERSION}"
        assert (root.joinpath("@acme", "dsh-plugin-demo", VERSION, "package.json")).is_file()
        # The only copy of the bytes survives for a retry.
        assert plugin_artifact_path(root, PACKAGE, VERSION).read_bytes() == data

    async def test_retry_finishes_a_promote_that_never_happened(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        """A crash between the row commit and ``os.replace`` must be recoverable.

        The committed upload row's canonical ``.tgz`` never appeared, so the
        request temp under ``.uploads/`` is the ONLY copy of the bytes.
        Reaping it would leave the row permanently unrecoverable (acquisition
        reads the canonical path, a re-upload 409s), so a temp naming this
        attempt's version is promoted instead.
        """
        data = _plugin_tgz()
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        root = plugin_root(config.data_root)
        temp = plugin_artifact_temp_path(root, PACKAGE, VERSION)
        write_plugin_artifact_temp(temp, data)
        canonical = plugin_artifact_path(root, PACKAGE, VERSION)
        assert not canonical.exists()
        plugin_id = await _insert_plugin_row(
            async_session_factory,
            source_type="upload",
            registry_url=None,
            acquisition_stage="extract",
        )

        async with httpx.AsyncClient() as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "discover"
        assert canonical.read_bytes() == data
        assert not (plugin_package_dir(root, PACKAGE) / ".uploads").exists()

    async def test_manifest_failure_is_a_retryable_error_row(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        manifest = {"name": PACKAGE, "version": VERSION, "main": "lib/index.js"}
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        token = "super-secret-token"
        plugin_id = await _insert_plugin_row(
            async_session_factory, registry_token_encrypted=box.encrypt(token)
        )
        async with _registry_client(_plugin_tgz(manifest)) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "error"
        assert plugin.acquisition_stage == "error"
        assert "dsh" in plugin.error_detail
        assert "error: invalid_plugin_package" in plugin.acquisition_log
        assert token not in plugin.error_detail
        assert token not in plugin.acquisition_log
        assert not plugin_root(config.data_root).joinpath("@acme").exists()

    async def test_retry_runs_acquisition_again_on_a_failed_row(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        """A recorded failure must remain re-runnable, not a permanent dead end.

        A failed attempt leaves ``error``/``error`` behind, so the entry guard
        has to accept that stage; otherwise ``acquire_plugin`` returns before
        doing anything and the row can never be cleared. The first pass fails
        on a manifest without the ``dsh`` block; the second, with a valid
        tarball, must store the bundle and reach ``discover``.
        """
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        plugin_id = await _insert_plugin_row(async_session_factory)
        broken = {"name": PACKAGE, "version": VERSION, "main": "lib/index.js"}
        async with _registry_client(_plugin_tgz(broken)) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert (plugin.acquisition_state, plugin.acquisition_stage) == ("error", "error")
        failed_attempts = plugin.acquisition_attempts
        assert plugin.error_detail

        async with _registry_client(_plugin_tgz()) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "discover"
        assert plugin.error_detail == ""
        assert plugin.acquisition_attempts == failed_attempts + 1
        assert plugin.storage_path == f"/opt/dsh-plugins/{PACKAGE}/{VERSION}"
        root = plugin_root(config.data_root)
        stored = root.joinpath("@acme", "dsh-plugin-demo", VERSION, "lib", "index.js")
        assert stored.read_bytes() == b"// host bundle\n"

    async def test_manifest_version_mismatch_is_an_error(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        plugin_id = await _insert_plugin_row(async_session_factory)
        manifest = {**MANIFEST, "version": "9.9.9"}
        async with _registry_client(_plugin_tgz(manifest)) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "error"
        assert "does not match" in plugin.error_detail

    async def test_missing_upload_artifact_is_an_error(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        plugin_id = await _insert_plugin_row(
            async_session_factory,
            source_type="upload",
            registry_url=None,
            acquisition_stage="extract",
        )
        async with httpx.AsyncClient() as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "error"
        assert "missing" in plugin.error_detail

    async def test_retry_repairs_a_leftover_tree_from_a_crashed_attempt(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        # Crash between storage and the final commit leaves a complete/partial
        # tree (and, for a registry source, the retained artifact) under a
        # still-``pending`` row. A retry must store cleanly instead of failing
        # "plugin version already stored" forever.
        tgz = _plugin_tgz()
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        root = plugin_root(config.data_root)
        leftover = root.joinpath("@acme", "dsh-plugin-demo", VERSION)
        leftover.mkdir(parents=True)
        (leftover / "package.json").write_text("{}")  # partial crashed tree
        plugin_artifact_path(root, PACKAGE, VERSION).write_bytes(tgz)  # earlier attempt
        plugin_id = await _insert_plugin_row(async_session_factory, acquisition_attempts=0)

        async with _registry_client(tgz) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "discover"
        assert plugin.error_detail == ""
        # The leftover was replaced by a complete tree from this attempt.
        assert (leftover / "lib" / "index.js").read_bytes() == b"// host bundle\n"
        assert plugin.checksum

    async def test_retry_after_a_failed_probe_replaces_the_stored_tree(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        # B3 leaves a complete tree + storage_path behind when the compatibility
        # probe fails (state error, stage error). A retry must re-acquire that
        # version, not die on "plugin version already stored": a non-upgrade
        # target tree is never serving (only ready plugins are enableable).
        tgz = _plugin_tgz()
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        root = plugin_root(config.data_root)
        tree = plugin_package_dir(root, PACKAGE) / VERSION
        tree.mkdir(parents=True)
        (tree / "package.json").write_text("{}")
        plugin_id = await _insert_plugin_row(
            async_session_factory,
            acquisition_state="error",
            acquisition_stage="error",
            acquisition_attempts=1,
            storage_path=f"/opt/dsh-plugins/{PACKAGE}/{VERSION}",
            bundle_entry="lib/index.js",
            error_detail="compatibility probe failed",
        )

        async with _registry_client(tgz) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert (plugin.acquisition_state, plugin.acquisition_stage) == ("pending", "discover")
        assert plugin.error_detail == ""
        assert (tree / "lib" / "index.js").read_bytes() == b"// host bundle\n"

    async def test_attempt_bookkeeping_is_owned_by_acquire_plugin(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ):
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        old_started = utcnow() - timedelta(hours=1)
        plugin_id = await _insert_plugin_row(
            async_session_factory,
            acquisition_attempts=1,
            acquisition_started_at=old_started,
            error_detail="stale failure from the previous attempt",
        )

        async def noop(*args: Any, **kwargs: Any) -> None:
            return None

        monkeypatch.setattr(plugin_packages, "_acquire", noop)
        async with httpx.AsyncClient() as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_attempts == 2
        assert plugin.acquisition_started_at is not None
        assert plugin.acquisition_started_at > old_started
        # Cleared at attempt start so a pending retry never shows stale reason.
        assert plugin.error_detail == ""

    async def test_pending_discover_is_terminal_for_acquisition(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        # A validated bundle awaiting B3's probe must not be re-fetched,
        # discarded, or demoted to error by an acquisition retry.
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        root = plugin_root(config.data_root)
        tree = plugin_package_dir(root, PACKAGE) / VERSION
        tree.mkdir(parents=True)
        (tree / "package.json").write_text("validated tree")
        plugin_id = await _insert_plugin_row(
            async_session_factory,
            acquisition_state="pending",
            acquisition_stage="discover",
            acquisition_attempts=4,
            storage_path=f"/opt/dsh-plugins/{PACKAGE}/{VERSION}",
        )

        def network(*args: Any) -> httpx.Response:
            raise AssertionError("discover-stage acquisition must not touch the network")

        async with httpx.AsyncClient(transport=httpx.MockTransport(network)) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "discover"
        assert plugin.acquisition_attempts == 4
        assert plugin.error_detail == ""
        assert (tree / "package.json").read_text() == "validated tree"

    async def test_ready_is_terminal_for_acquisition(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        plugin_id = await _insert_plugin_row(
            async_session_factory,
            acquisition_state="ready",
            acquisition_stage="discover",
            acquisition_attempts=2,
            storage_path=f"/opt/dsh-plugins/{PACKAGE}/{VERSION}",
        )
        async with httpx.AsyncClient() as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "ready"
        assert plugin.acquisition_stage == "discover"
        assert plugin.acquisition_attempts == 2
        assert plugin.error_detail == ""

    async def test_leftover_staging_is_reaped_by_the_next_attempt(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        tgz = _plugin_tgz()
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        root = plugin_root(config.data_root)
        package_dir = plugin_package_dir(root, PACKAGE)
        residue = package_dir / ".staging" / "crashed-attempt"
        residue.mkdir(parents=True)
        (residue / "huge.bin").write_bytes(b"x" * 1024)
        plugin_id = await _insert_plugin_row(async_session_factory, acquisition_attempts=0)

        async with _registry_client(tgz) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_stage == "discover"
        assert not residue.exists()
        assert not (package_dir / ".staging").exists()

    async def test_cleanup_failure_is_recorded_not_swallowed(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ):
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        root = plugin_root(config.data_root)
        residue = plugin_package_dir(root, PACKAGE) / VERSION
        residue.mkdir(parents=True)
        (residue / "package.json").write_text("{}")
        plugin_id = await _insert_plugin_row(async_session_factory, acquisition_attempts=0)

        def locked(*args: Any, **kwargs: Any) -> None:
            raise OSError("file is locked by another process")

        monkeypatch.setattr(plugin_packages.shutil, "rmtree", locked)
        # A mock registry keeps the mutated (swallowed) path fast and
        # deterministic: it would then succeed and never surface the cleanup.
        async with _registry_client(_plugin_tgz()) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "error"
        assert plugin.acquisition_stage == "error"
        assert "clean up" in plugin.error_detail

    async def test_upgrade_keeps_the_live_tree_and_artifact(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        # Decision C: acquisition stages pending_version, never `version`.
        live_version = VERSION
        upgrade_version = "2.0.0"
        upgrade_tgz = _plugin_tgz({**MANIFEST, "version": upgrade_version})
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        root = plugin_root(config.data_root)
        package_dir = plugin_package_dir(root, PACKAGE)

        live_tree = package_dir / live_version
        live_tree.mkdir(parents=True)
        (live_tree / "package.json").write_text("live serving tree")
        live_artifact = plugin_artifact_path(root, PACKAGE, live_version)
        live_artifact.write_bytes(b"live serving artifact")

        temp = plugin_artifact_temp_path(root, PACKAGE, upgrade_version)
        write_plugin_artifact_temp(temp, upgrade_tgz)
        promote_plugin_artifact(temp, plugin_artifact_path(root, PACKAGE, upgrade_version))

        # A crashed attempt's residue for the PENDING version must be cleared.
        residue = package_dir / upgrade_version
        residue.mkdir()
        (residue / "junk.bin").write_bytes(b"residue")

        plugin_id = await _insert_plugin_row(
            async_session_factory,
            source_type="upload",
            registry_url=None,
            acquisition_stage="extract",
            acquisition_attempts=0,
            pending_version=upgrade_version,
            storage_path=f"/opt/dsh-plugins/{PACKAGE}/{live_version}",
            bundle_entry="lib/index.js",
            checksum="a" * 64,
        )

        def no_network(request: httpx.Request) -> httpx.Response:
            raise AssertionError("upload acquisition must not touch the network")

        async with httpx.AsyncClient(transport=httpx.MockTransport(no_network)) as client:
            await acquire_plugin(
                plugin_id,
                sessionmaker=async_session_factory,
                client=client,
                config=config,
                secret_box=box,
            )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        # The live version keeps serving, untouched.
        assert plugin.version == live_version
        assert plugin.storage_path == f"/opt/dsh-plugins/{PACKAGE}/{live_version}"
        assert plugin.checksum == "a" * 64
        assert (live_tree / "package.json").read_text() == "live serving tree"
        assert live_artifact.read_bytes() == b"live serving artifact"
        # The pending version was re-staged and is queued for B4 to promote.
        assert plugin.pending_version == upgrade_version
        assert plugin.staging_path == f"/opt/dsh-plugins/{PACKAGE}/{upgrade_version}"
        assert plugin.acquisition_stage == "discover"
        assert (residue / "lib" / "index.js").read_bytes() == b"// host bundle\n"
        assert not (residue / "junk.bin").exists()

    async def test_superseded_attempt_cannot_write_its_error(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
    ):
        plugin_id = await _insert_plugin_row(async_session_factory, acquisition_attempts=0)
        first = await plugin_packages._begin_attempt(async_session_factory, plugin_id)
        second = await plugin_packages._begin_attempt(async_session_factory, plugin_id)
        assert first is not None and second is not None and first != second

        await plugin_packages._mark_acquisition_error(
            async_session_factory, plugin_id, first, PluginPackageError("stale loser")
        )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "fetch"
        assert "stale loser" not in plugin.error_detail
        assert plugin.acquisition_attempts == 2

        await plugin_packages._mark_acquisition_error(
            async_session_factory, plugin_id, second, PluginPackageError("current owner")
        )
        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_state == "error"
        assert "current owner" in plugin.error_detail
        assert plugin.acquisition_attempts == 2

    def test_attempt_tokens_are_strictly_increasing(self):
        """The fence token must be unique even when the clock is coarse.

        ``datetime.now`` ticks in ~15 ms on some platforms, so two attempts in
        the same tick would share a token and the losing attempt could win a
        write it does not own. The token source bumps past the previous value.
        """
        tokens = [plugin_packages.next_attempt_token() for _ in range(50)]
        assert tokens == sorted(tokens)
        assert len(set(tokens)) == len(tokens)

    async def test_interleaved_attempts_count_twice_and_loser_cannot_clobber(
        self,
        tmp_path: Path,
        async_session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ):
        tgz = _plugin_tgz()
        config = _config(tmp_path)
        box = SecretBox(config.master_key)
        plugin_id = await _insert_plugin_row(async_session_factory, acquisition_attempts=0)
        first_fetch = asyncio.Event()
        release_loser = asyncio.Event()
        calls = 0

        async def fake_fetch(
            client: httpx.AsyncClient,
            package: str,
            version: str,
            registry_url: str,
            token: str = "",
        ) -> bytes:
            nonlocal calls
            calls += 1
            if calls == 1:
                first_fetch.set()
                await release_loser.wait()
                raise PluginFetchError("network down for the losing attempt")
            return tgz

        monkeypatch.setattr(plugin_packages, "fetch_registry", fake_fetch)
        async with httpx.AsyncClient() as client:
            loser = asyncio.create_task(
                acquire_plugin(
                    plugin_id,
                    sessionmaker=async_session_factory,
                    client=client,
                    config=config,
                    secret_box=box,
                )
            )
            await asyncio.wait_for(first_fetch.wait(), timeout=5)
            winner = asyncio.create_task(
                acquire_plugin(
                    plugin_id,
                    sessionmaker=async_session_factory,
                    client=client,
                    config=config,
                    secret_box=box,
                )
            )
            await asyncio.wait_for(winner, timeout=5)
            release_loser.set()
            await asyncio.wait_for(loser, timeout=5)

        plugin = await _reload_plugin(async_session_factory, plugin_id)
        assert plugin.acquisition_attempts == 2
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "discover"
        assert "error:" not in plugin.acquisition_log
        assert calls == 2


# --- B4: re-derive a staged tree's manifest / entry ------------------------


def test_read_stored_manifest_round_trips_a_stored_tree(tmp_path: Path):
    bundle = extract_and_validate(_plugin_tgz())
    target = store_plugin_bundle(
        plugin_root(tmp_path), bundle.package_name, bundle.version, bundle
    )
    assert read_stored_manifest(target) == (PACKAGE, VERSION, "lib/index.js")


def test_read_stored_manifest_rejects_a_missing_tree(tmp_path: Path):
    with pytest.raises(PluginPackageError, match="missing"):
        read_stored_manifest(tmp_path / "absent")


def test_read_stored_manifest_reapplies_the_manifest_gate(tmp_path: Path):
    bundle = extract_and_validate(_plugin_tgz())
    target = store_plugin_bundle(
        plugin_root(tmp_path), bundle.package_name, bundle.version, bundle
    )
    # A staged tree whose entry vanished must fail the same gate as an archive.
    (target / "lib" / "index.js").unlink()
    with pytest.raises(PluginPackageError):
        read_stored_manifest(target)


def test_read_stored_manifest_ignores_symlinked_files(tmp_path: Path):
    bundle = extract_and_validate(_plugin_tgz())
    target = store_plugin_bundle(
        plugin_root(tmp_path), bundle.package_name, bundle.version, bundle
    )
    outside = tmp_path / "outside.js"
    outside.write_text("// not part of the bundle\n", encoding="utf-8")
    entry = target / "lib" / "index.js"
    entry.unlink()
    try:
        os.symlink(outside, entry)
    except (OSError, NotImplementedError):
        pytest.skip("filesystem symlinks are unavailable in this environment")
    # os.walk LISTS the symlink even with followlinks=False; the helper's
    # islink filter is what keeps it out of the manifest file set, so the
    # entry no longer resolves and the gate fails.
    with pytest.raises(PluginPackageError):
        read_stored_manifest(target)


def test_read_stored_manifest_excludes_symlink_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Portable version of the check above: exercising the islink filter even
    # where the OS refuses to create a symlink (Windows without developer mode).
    bundle = extract_and_validate(_plugin_tgz())
    target = store_plugin_bundle(
        plugin_root(tmp_path), bundle.package_name, bundle.version, bundle
    )
    real_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        return self.name == "index.js" or real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    with pytest.raises(PluginPackageError):
        read_stored_manifest(target)
