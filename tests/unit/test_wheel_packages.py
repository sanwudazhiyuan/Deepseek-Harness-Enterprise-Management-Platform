"""Unit tests for offline wheel package validation and storage (catalog §4.2)."""

from __future__ import annotations

import io
import os
import stat
import zipfile
from pathlib import Path

import pytest

from platform_api.services import wheel_packages
from platform_api.services.wheel_packages import (
    WheelPackageError,
    WheelPackageTooLarge,
    store_wheels,
    validate_wheel_package,
)

SAMPLE = "demo-1.0.0-py3-none-any.whl"


def _zip(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, payload in entries:
            zf.writestr(name, payload)
    return buf.getvalue()


def _zip_modes(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, payload, mode in entries:
            info = zipfile.ZipInfo("entry")
            info.filename = name
            info.external_attr = mode << 16
            zf.writestr(info, payload)
    return buf.getvalue()


def _force_zip64_tail(data: bytes) -> bytes:
    """Rewrite a small archive to use a zip64 EOCD, keeping it readable."""
    eocd_pos = data.rfind(b"PK\x05\x06")
    eocd = bytearray(data[eocd_pos:])
    total = int.from_bytes(eocd[10:12], "little")
    cd_size = int.from_bytes(eocd[12:16], "little")
    cd_offset = int.from_bytes(eocd[16:20], "little")
    record = bytearray(56)
    record[0:4] = b"PK\x06\x06"
    record[4:12] = (44).to_bytes(8, "little")  # size of the record minus 12
    record[12:16] = (45).to_bytes(2, "little")
    record[14:16] = (45).to_bytes(2, "little")
    record[24:32] = total.to_bytes(8, "little")
    record[32:40] = total.to_bytes(8, "little")
    record[40:48] = cd_size.to_bytes(8, "little")
    record[48:56] = cd_offset.to_bytes(8, "little")
    locator = bytearray(20)
    locator[0:4] = b"PK\x06\x07"
    locator[8:16] = eocd_pos.to_bytes(8, "little")
    locator[16:20] = (1).to_bytes(4, "little")
    # Signal zip64 in the classic EOCD entry count.
    eocd[10:12] = (0xFFFF).to_bytes(2, "little")
    return data[:eocd_pos] + bytes(record) + bytes(locator) + bytes(eocd)


def test_validate_returns_sorted_filenames() -> None:
    data = _zip(
        [
            ("b-1.0.0-py3-none-any.whl", b"b"),
            ("a-1.0.0-py3-none-any.whl", b"a"),
        ]
    )
    package = validate_wheel_package(data)
    assert package.filenames == ("a-1.0.0-py3-none-any.whl", "b-1.0.0-py3-none-any.whl")


def test_validate_rejects_empty_archive() -> None:
    with pytest.raises(WheelPackageError, match="empty"):
        validate_wheel_package(_zip([]))


def test_validate_names_incompatible_tag() -> None:
    bad = "demo-1.0.0-cp312-cp312-manylinux_2_28_x86_64.whl"
    with pytest.raises(WheelPackageError, match=bad):
        validate_wheel_package(_zip([(bad, b"x")]))


def test_validate_rejects_malformed_wheel_filename() -> None:
    with pytest.raises(WheelPackageError, match="malformed"):
        validate_wheel_package(_zip([("notawheel.whl", b"x")]))


def test_validate_compressed_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _zip([(SAMPLE, b"payload")])
    monkeypatch.setattr(wheel_packages, "MAX_COMPRESSED_BYTES", len(data) - 1)
    with pytest.raises(WheelPackageTooLarge):
        validate_wheel_package(data)


def test_store_writes_bytes_and_overwrites(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    first = validate_wheel_package(_zip([(SAMPLE, b"first")]))
    store_wheels(wheelhouse, first)
    assert (wheelhouse / SAMPLE).read_bytes() == b"first"

    second = validate_wheel_package(_zip([(SAMPLE, b"second")]))
    store_wheels(wheelhouse, second)
    assert (wheelhouse / SAMPLE).read_bytes() == b"second"


def test_validate_rejects_casefold_duplicate() -> None:
    # A case-insensitive wheelhouse filesystem would resolve both to one file.
    data = _zip([(SAMPLE, b"a"), ("DEMO-1.0.0-py3-none-any.whl", b"b")])
    with pytest.raises(WheelPackageError, match="case-insensitive"):
        validate_wheel_package(data)


def test_validate_rejects_non_regular_entry() -> None:
    data = _zip_modes([(SAMPLE, b"x", stat.S_IFIFO | 0o644)])
    with pytest.raises(WheelPackageError, match="unsupported entry type"):
        validate_wheel_package(data)


def test_validate_rejects_aggregate_uncompressed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wheel_packages, "MAX_UNCOMPRESSED_BYTES", 10)
    data = _zip(
        [
            ("a-1.0.0-py3-none-any.whl", b"12345678"),
            ("b-1.0.0-py3-none-any.whl", b"12345678"),
        ]
    )
    with pytest.raises(WheelPackageError, match="total uncompressed"):
        validate_wheel_package(data)


def test_validate_rejects_too_many_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wheel_packages, "MAX_ENTRIES", 1)
    data = _zip([(SAMPLE, b"a"), ("other-1.0.0-py3-none-any.whl", b"b")])
    with pytest.raises(WheelPackageError, match="entries"):
        validate_wheel_package(data)


def test_entry_count_precheck_rejects_without_opening(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _zip([(SAMPLE, b"a"), ("other-1.0.0-py3-none-any.whl", b"b")])
    monkeypatch.setattr(wheel_packages, "MAX_ENTRIES", 1)

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("ZipFile must not be constructed for an over-count archive")

    monkeypatch.setattr(wheel_packages.zipfile, "ZipFile", _boom)
    with pytest.raises(WheelPackageError, match="entries"):
        validate_wheel_package(data)


def test_validate_accepts_zip64_small_archive() -> None:
    data = _zip([(SAMPLE, b"payload")])
    zip64 = _force_zip64_tail(data)
    assert wheel_packages._declared_entry_count(zip64) == 1
    package = validate_wheel_package(zip64)
    assert package.filenames == (SAMPLE,)


def test_validate_backslash_path_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _zip([("zzz/zzz", b"x")])
    # zipfile replaces os.sep with "/" on read, so neutralise that on Windows
    # to test the validator the way the Linux production host sees the bytes.
    data = data.replace(b"zzz/zzz", b"zzz" + bytes([0x5C]) + b"zzz")
    monkeypatch.setattr(os, "sep", "/")
    with pytest.raises(WheelPackageError, match="root"):
        validate_wheel_package(data)


def test_store_cleans_staging_after_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    package = validate_wheel_package(_zip([(SAMPLE, b"payload")]))

    def _fail_replace(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(wheel_packages.os, "replace", _fail_replace)
    with pytest.raises(WheelPackageError):
        store_wheels(wheelhouse, package)
    assert wheelhouse.is_dir()
    assert list(wheelhouse.iterdir()) == []


def test_store_rejects_wheelhouse_that_is_a_file(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.write_bytes(b"not a directory")
    package = validate_wheel_package(_zip([(SAMPLE, b"payload")]))
    with pytest.raises(WheelPackageError):
        store_wheels(wheelhouse, package)
