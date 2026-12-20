from __future__ import annotations

import io
import lzma
import tarfile
import zipfile
from pathlib import Path

from lineboot.core.fat_reader import build_minimal_fat16_image
from lineboot.core.ventoy_native import (
    ALIGN_1MIB_SECTORS,
    SECTOR_SIZE,
    VTOYEFI_SECTORS,
    install_ventoy_gpt_native,
    parse_gpt_table,
)
from lineboot.core.ventoy_provider import import_local_ventoy_source


def _make_ventoy_payload(base_dir: Path) -> tuple:
    boot_bytes = b"\xFA\x31\xC0" + b"VTOYBOOT" * 60
    core_bytes = b"VTOYCORE" * 1024
    vtoyefi_bytes = build_minimal_fat16_image(
        {
            "EFI/BOOT/BOOTX64.EFI": b"MZ-X64",
            "EFI/BOOT/BOOTAA64.EFI": b"MZ-ARM64",
        },
        volume_label="VTOYEFI",
        size_bytes=4 * 1024 * 1024,
    )
    ver_bytes = b"1.0.99\n"

    root = base_dir / "ventoy-1.0.99"
    (root / "boot").mkdir(parents=True)
    (root / "ventoy").mkdir(parents=True)
    (root / "boot" / "boot.img").write_bytes(boot_bytes.ljust(512, b"\x00"))
    (root / "boot" / "core.img.xz").write_bytes(lzma.compress(core_bytes))
    (root / "ventoy" / "ventoy.disk.img.xz").write_bytes(lzma.compress(vtoyefi_bytes))
    (root / "ventoy" / "version").write_text("1.0.99\n", encoding="utf-8")
    (root / "Ventoy2Disk.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    return root, core_bytes, vtoyefi_bytes


def test_import_local_ventoy_zip_targz_and_dir(tmp_path: Path) -> None:
    root, _core, _vtoy = _make_ventoy_payload(tmp_path / "src")

    # Directory
    b_dir = import_local_ventoy_source(root, tmp_path / "cache_dir")
    assert b_dir.version == "1.0.99"
    assert b_dir.has_linux_script is True
    assert b_dir.boot_img is not None

    # .tar.gz
    tgz = tmp_path / "ventoy.tar.gz"
    with tarfile.open(str(tgz), "w:gz") as tf:
        tf.add(str(root), arcname="ventoy-1.0.99")
    b_tgz = import_local_ventoy_source(tgz, tmp_path / "cache_tgz")
    assert b_tgz.version == "1.0.99"
    assert b_tgz.disk_img_xz is not None

    # .zip
    zp = tmp_path / "ventoy.zip"
    with zipfile.ZipFile(str(zp), "w") as zf:
        for p in root.rglob("*"):
            if p.is_file():
                zf.write(str(p), arcname=str(Path("ventoy-1.0.99") / p.relative_to(root)))
    b_zip = import_local_ventoy_source(zp, tmp_path / "cache_zip")
    assert b_zip.version == "1.0.99"
    assert b_zip.core_img_xz is not None


def test_install_ventoy_gpt_native_layout_and_crc(tmp_path: Path) -> None:
    root, core_bytes, vtoyefi_bytes = _make_ventoy_payload(tmp_path / "payload")
    bundle = import_local_ventoy_source(root, tmp_path / "unused")

    disk_size = 128 * 1024 * 1024
    disk_file = tmp_path / "virtual_usb.bin"
    with disk_file.open("wb") as fp:
        fp.truncate(disk_size)

    p1, p2 = install_ventoy_gpt_native(disk_file, disk_size, reserve_mb=32, bundle=bundle)
    total_sectors = disk_size // SECTOR_SIZE

    with disk_file.open("rb") as fp:
        parsed = parse_gpt_table(fp, total_sectors)
        assert len(parsed) == 2
        assert parsed[0].name == "Ventoy"
        assert parsed[0].start_lba == ALIGN_1MIB_SECTORS
        assert parsed[1].name == "VTOYEFI"
        assert parsed[1].sector_count == VTOYEFI_SECTORS
        assert p1.start_lba == parsed[0].start_lba
        assert p2.start_lba == parsed[1].start_lba

        # Verify core.img at LBA 34
        fp.seek(34 * SECTOR_SIZE)
        assert fp.read(len(core_bytes)) == core_bytes

        # Verify VTOYEFI contents
        fp.seek(parsed[1].start_lba * SECTOR_SIZE)
        assert fp.read(len(vtoyefi_bytes)) == vtoyefi_bytes

        # Verify >= 32 MiB free space at tail before backup GPT
        tail_free_bytes = ((total_sectors - 33 - 1) - parsed[1].end_lba) * SECTOR_SIZE
        assert tail_free_bytes >= 32 * 1024 * 1024
