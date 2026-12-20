from __future__ import annotations

import io
import os
from pathlib import Path

import pycdlib
import pytest

from lineboot.core.iso_inspector import (
    GPT_TYPE_ESP,
    UnsupportedImageError,
    _is_within_dir,
    _validate_safe_iso_rel_path,
    extract_eltorito_efi,
    extract_iso_to_dir,
    inspect_image,
)
from lineboot.core.models import CpuArch, Zone
from tests.fixtures.iso_factory import (
    make_eltorito_only_la64_iso,
    make_kylin_arm64_iso,
    make_kylin_loongarch_iso,
    make_single_partition_fat_img,
    make_whole_disk_gpt_img,
    make_whole_disk_mbr_img,
    make_windows_x64_iso,
    make_zhaoxin_linux_x64_iso,
)


def test_detect_kylin_loongarch_iso(tmp_path: Path) -> None:
    iso_path = make_kylin_loongarch_iso(tmp_path / "kylin_la64.iso")
    info = inspect_image(iso_path)
    assert info.arch == CpuArch.LOONGARCH64
    assert info.default_zone == Zone.TAIL
    assert info.zone == Zone.TAIL
    assert info.allow_zone_switch is True
    assert info.is_windows_iso is False
    assert info.has_efi_dir is True
    assert info.efi_in_eltorito is False
    assert info.has_casper is True
    assert info.kernel_hint_path == "/casper/vmlinuz"
    assert info.volume_label == "Kylin-Desktop-V10-SP1-LA64"
    assert any("BOOTLOONGARCH64.EFI" in p.upper() for p in info.efi_boot_files)


def test_detect_kylin_arm64_iso(tmp_path: Path) -> None:
    iso_path = make_kylin_arm64_iso(tmp_path / "kylin_arm64.iso")
    info = inspect_image(iso_path)
    assert info.arch == CpuArch.ARM64
    assert info.default_zone == Zone.TAIL
    assert info.allow_zone_switch is True
    assert any("BOOTAA64.EFI" in p.upper() for p in info.efi_boot_files)


def test_detect_windows_and_zhaoxin_x64_isos(tmp_path: Path) -> None:
    win_iso = make_windows_x64_iso(tmp_path / "win11.iso")
    win_info = inspect_image(win_iso)
    assert win_info.arch == CpuArch.X86_64
    assert win_info.is_windows_iso is True
    assert win_info.default_zone == Zone.VENTOY
    assert win_info.allow_zone_switch is False

    zx_iso = make_zhaoxin_linux_x64_iso(tmp_path / "kylin_x64.iso")
    zx_info = inspect_image(zx_iso)
    assert zx_info.arch == CpuArch.X86_64
    assert zx_info.is_windows_iso is False
    assert zx_info.default_zone == Zone.VENTOY
    assert zx_info.allow_zone_switch is True


def test_detect_and_extract_eltorito_only_la64_efi(tmp_path: Path) -> None:
    iso_path = make_eltorito_only_la64_iso(tmp_path / "la64_et.iso")
    info = inspect_image(iso_path)
    assert info.arch == CpuArch.LOONGARCH64
    assert info.has_efi_dir is False
    assert info.efi_in_eltorito is True
    assert info.default_zone == Zone.TAIL

    out_dir = tmp_path / "efi_out"
    extracted = extract_eltorito_efi(iso_path, out_dir)
    assert len(extracted) >= 1
    efi_bin = out_dir / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI"
    assert efi_bin.exists()
    assert b"ET-LA64-EFI-PAYLOAD" in efi_bin.read_bytes()


def test_extract_iso_to_dir_and_reject_path_traversal(tmp_path: Path) -> None:
    iso_path = make_kylin_loongarch_iso(tmp_path / "kylin.iso")
    dest = tmp_path / "extracted"
    written = extract_iso_to_dir(iso_path, dest)
    assert written > 0
    assert (dest / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").exists()
    assert (dest / "casper" / "filesystem.squashfs").exists()

    with pytest.raises(ValueError, match="Unsafe path traversal"):
        _validate_safe_iso_rel_path("../escape.txt")
    with pytest.raises(ValueError, match="Unsafe path traversal"):
        _validate_safe_iso_rel_path("EFI/../../escape.txt")
    with pytest.raises(ValueError, match="Unsafe path traversal"):
        _validate_safe_iso_rel_path("/etc/passwd")


def test_img_single_partition_vs_whole_disk(tmp_path: Path) -> None:
    single = make_single_partition_fat_img(tmp_path / "single.img", with_arm64_efi=True)
    info = inspect_image(single)
    assert info.is_img is True
    assert info.zone == Zone.TAIL
    assert info.allow_zone_switch is False
    assert info.arch == CpuArch.ARM64
    assert info.img_gpt_type_guid == GPT_TYPE_ESP

    gpt_disk = make_whole_disk_gpt_img(tmp_path / "whole_gpt.img")
    with pytest.raises(UnsupportedImageError, match="整盘"):
        inspect_image(gpt_disk)

    mbr_disk = make_whole_disk_mbr_img(tmp_path / "whole_mbr.img")
    with pytest.raises(UnsupportedImageError, match="整盘"):
        inspect_image(mbr_disk)


def test_is_within_dir_handles_windows_drive_roots(tmp_path: Path) -> None:
    if os.name == "nt":
        assert _is_within_dir(Path("G:\\.disk\\.kylin-osinfo"), Path("G:\\"), allow_equal=False) is True
        assert _is_within_dir(Path("G:\\foobar\\x"), Path("G:\\foo"), allow_equal=False) is False
        assert _is_within_dir(Path("D:\\x"), Path("C:\\"), allow_equal=False) is False
        assert _is_within_dir(Path("G:\\"), Path("G:\\"), allow_equal=False) is False
        assert _is_within_dir(Path("G:\\"), Path("G:\\"), allow_equal=True) is True
    foo = tmp_path / "foo"
    foobar = tmp_path / "foobar"
    foo.mkdir()
    foobar.mkdir()
    assert _is_within_dir(foo / "a.txt", foo, allow_equal=False) is True
    assert _is_within_dir(foobar / "a.txt", foo, allow_equal=False) is False
    assert _is_within_dir(foo, foo, allow_equal=False) is False
    assert _is_within_dir(foo, foo, allow_equal=True) is True


def test_extract_iso_skips_symlinks_and_writes_zero_byte_files(tmp_path: Path) -> None:
    iso_path = tmp_path / "kylin_like.iso"
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09")
    iso.add_directory("/DISK", rr_name=".disk")
    osinfo = b"Kylin Desktop V10 SP1\n"
    iso.add_fp(io.BytesIO(osinfo), len(osinfo), iso_path="/DISK/OSINFO.;1", rr_name=".kylin-osinfo")
    iso.add_fp(io.BytesIO(b""), 0, iso_path="/DISK/BASEINST.;1", rr_name="base_installable")
    iso.add_symlink(symlink_path="/UBUNTU.;1", rr_symlink_name="ubuntu", rr_path=".")
    iso.write(str(iso_path))
    iso.close()

    dest = tmp_path / "out"
    calls = []
    written = extract_iso_to_dir(
        iso_path,
        dest,
        progress_cb=lambda done, total: calls.append((done, total)),
    )
    assert written == len(osinfo)
    assert (dest / ".disk" / ".kylin-osinfo").read_bytes() == osinfo
    assert (dest / ".disk" / "base_installable").exists()
    assert (dest / ".disk" / "base_installable").stat().st_size == 0
    assert not (dest / "ubuntu").exists()
    assert len(calls) >= 2
