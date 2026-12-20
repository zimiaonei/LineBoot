from __future__ import annotations

import io
import importlib.util
import json
import lzma
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from lineboot.core.fat_reader import build_minimal_fat16_image
from lineboot.core.ventoy_native import (
    ALIGN_1MIB_SECTORS,
    SECTOR_SIZE,
    VTOYEFI_SECTORS,
    GptDiskLayout,
    GptPartitionSpec,
    install_ventoy_gpt_native,
    parse_gpt_table,
    read_gpt_layout,
    write_gpt_layout,
)
from lineboot.core.ventoy_provider import (
    _probe_bundle_dir,
    find_ventoy_bundle,
    import_local_ventoy_source,
)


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


def test_install_ventoy_gpt_native_slices_mbr_padded_core_and_patches_offsets(tmp_path: Path) -> None:
    """Match official VentoyWorker.sh behavior for 2047-sector zero-padded core.img."""
    boot = bytearray(512)
    boot[92] = 0x01
    core = bytearray(2047 * SECTOR_SIZE)
    core[500] = 0x02
    core[2014 * SECTOR_SIZE - 1] = 0xAB
    vtoyefi = build_minimal_fat16_image({"EFI/BOOT/BOOTX64.EFI": b"MZ"}, volume_label="VTOYEFI")

    root = tmp_path / "ventoy-1.1.19"
    (root / "boot").mkdir(parents=True)
    (root / "ventoy").mkdir(parents=True)
    (root / "boot" / "boot.img").write_bytes(bytes(boot))
    (root / "boot" / "core.img.xz").write_bytes(lzma.compress(bytes(core)))
    (root / "ventoy" / "ventoy.disk.img.xz").write_bytes(lzma.compress(vtoyefi))
    (root / "ventoy" / "version").write_text("1.1.19\n", encoding="utf-8")

    bundle = _probe_bundle_dir(root, prefer_platform="linux")
    assert bundle is not None

    disk_size = 128 * 1024 * 1024
    disk_file = tmp_path / "usb.bin"
    with disk_file.open("wb") as fp:
        fp.truncate(disk_size)

    install_ventoy_gpt_native(disk_file, disk_size, reserve_mb=0, bundle=bundle)
    with disk_file.open("rb") as fp:
        mbr = fp.read(512)
        assert mbr[92] == 0x22
        fp.seek(17908)
        assert fp.read(1) == b"\x23"
        fp.seek(2048 * SECTOR_SIZE - 1)
        assert fp.read(1) == b"\xAB"
        parse_gpt_table(fp, disk_size // SECTOR_SIZE)

    # Non-zero payload past 2014 sectors must fail loudly
    core_bad = bytearray(core)
    core_bad[2014 * SECTOR_SIZE] = 0x01
    (root / "boot" / "core.img.xz").write_bytes(lzma.compress(bytes(core_bad)))
    with pytest.raises(ValueError):
        install_ventoy_gpt_native(disk_file, disk_size, reserve_mb=0, bundle=bundle)


def test_probe_bundle_dir_prefers_matching_platform(tmp_path: Path) -> None:
    vendor = tmp_path / "vendor" / "ventoy"
    win_dir = vendor / "windows" / "ventoy-1.1.19"
    linux_dir = vendor / "linux" / "ventoy-1.1.19"
    (win_dir / "ventoy").mkdir(parents=True)
    (linux_dir / "boot").mkdir(parents=True)
    (linux_dir / "ventoy").mkdir(parents=True)

    (win_dir / "Ventoy2Disk.exe").write_bytes(b"MZ")
    (win_dir / "ventoy" / "version").write_text("1.1.19\n", encoding="utf-8")

    (linux_dir / "Ventoy2Disk.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (linux_dir / "boot" / "boot.img").write_bytes(b"\x00" * 512)
    (linux_dir / "boot" / "core.img.xz").write_bytes(lzma.compress(b"C"))
    (linux_dir / "ventoy" / "ventoy.disk.img.xz").write_bytes(lzma.compress(b"D"))
    (linux_dir / "ventoy" / "version").write_text("1.1.19\n", encoding="utf-8")

    b_win = _probe_bundle_dir(vendor, prefer_platform="windows")
    assert b_win is not None
    assert b_win.has_windows_cli is True
    assert b_win.root_dir == win_dir.resolve()
    assert b_win.version == "1.1.19"

    b_linux = _probe_bundle_dir(vendor, prefer_platform="linux")
    assert b_linux is not None
    assert b_linux.has_linux_script is True
    assert b_linux.root_dir == linux_dir.resolve()
    assert b_linux.version == "1.1.19"


def test_find_ventoy_bundle_priority_and_meipass(tmp_path: Path, monkeypatch) -> None:
    meipass = tmp_path / "meipass"
    bundled = meipass / "vendor" / "ventoy" / "ventoy-1.1.19"
    bundled.mkdir(parents=True)
    (bundled / "Ventoy2Disk.exe").write_bytes(b"MZ")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "LineBoot.exe"))

    cfg_path = tmp_path / "config.json"
    b = find_ventoy_bundle(config_path=cfg_path)
    assert b is not None
    assert b.root_dir == bundled.resolve()
    assert b.version == "1.1.19"

    # Explicit user config overrides bundled _MEIPASS
    custom = tmp_path / "custom_ventoy" / "ventoy-1.2.0"
    (custom / "ventoy").mkdir(parents=True)
    (custom / "Ventoy2Disk.exe").write_bytes(b"MZ")
    (custom / "ventoy" / "version").write_text("1.2.0\n", encoding="utf-8")
    cfg_path.write_text(json.dumps({"ventoy_dir": str(custom)}), encoding="utf-8")

    b_override = find_ventoy_bundle(config_path=cfg_path)
    assert b_override is not None
    assert b_override.version == "1.2.0"
    assert b_override.root_dir == custom.resolve()


def test_build_deb_embeds_linux_ventoy_preserving_exec_modes(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    build_deb_py = project_root / "packaging" / "linux" / "build_deb.py"
    spec = importlib.util.spec_from_file_location("lineboot_build_deb", str(build_deb_py))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Synthetic linux archive with 0o755 shell script and ELF tool binary
    fake_root = tmp_path / "fake_repo"
    archives_dir = fake_root / "vendor" / "ventoy" / "archives"
    archives_dir.mkdir(parents=True)
    archive = archives_dir / "ventoy-1.0.99-linux.tar.gz"
    with tarfile.open(str(archive), "w:gz") as tf:
        for arc, data, mode in [
            ("./ventoy-1.0.99/Ventoy2Disk.sh", b"#!/bin/sh\necho ok\n", 0o755),
            ("./ventoy-1.0.99/tool/x86_64/xzcat", b"\x7fELFtool", 0o755),
            ("./ventoy-1.0.99/ventoy/version", b"1.0.99\n", 0o644),
            ("./ventoy-1.0.99/ShouldSkip.exe", b"MZ", 0o755),
        ]:
            info = tarfile.TarInfo(name=arc)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))

    out_buf = io.BytesIO()
    with tarfile.open(fileobj=out_buf, mode="w", format=tarfile.GNU_FORMAT) as dst_tf:
        src_tag = mod._add_linux_ventoy_to_tar(dst_tf, fake_root, mtime=1700000000)
    assert src_tag == "archive:ventoy-1.0.99-linux.tar.gz"

    out_buf.seek(0)
    with tarfile.open(fileobj=out_buf, mode="r") as check_tf:
        by_name = {m.name: m for m in check_tf.getmembers()}
        assert "./usr/lib/lineboot/vendor/ventoy/ventoy-1.0.99/Ventoy2Disk.sh" in by_name
        assert (by_name["./usr/lib/lineboot/vendor/ventoy/ventoy-1.0.99/Ventoy2Disk.sh"].mode & 0o777) == 0o755
        assert (by_name["./usr/lib/lineboot/vendor/ventoy/ventoy-1.0.99/tool/x86_64/xzcat"].mode & 0o777) == 0o755
        assert (by_name["./usr/lib/lineboot/vendor/ventoy/ventoy-1.0.99/ventoy/version"].mode & 0o777) == 0o644
        assert not any(name.lower().endswith(".exe") for name in by_name)


def test_read_write_gpt_layout_preserves_sparse_slots_and_guids(tmp_path: Path) -> None:
    root, _core, _vtoy = _make_ventoy_payload(tmp_path / "payload_sparse")
    bundle = import_local_ventoy_source(root, tmp_path / "unused_sparse")
    disk_size = 128 * 1024 * 1024
    total_sectors = disk_size // SECTOR_SIZE
    disk_file = tmp_path / "sparse.bin"
    with disk_file.open("wb") as fp:
        fp.truncate(disk_size)
    install_ventoy_gpt_native(disk_file, disk_size, reserve_mb=32, bundle=bundle)

    with disk_file.open("r+b") as fp:
        layout = read_gpt_layout(fp, total_sectors)
        orig_guid = layout.disk_guid
        p2_end = layout.slots[2].end_lba
        slot4_start = ((p2_end + 1 + ALIGN_1MIB_SECTORS - 1) // ALIGN_1MIB_SECTORS) * ALIGN_1MIB_SECTORS + ALIGN_1MIB_SECTORS
        slot4 = GptPartitionSpec(
            name="SPARSE-4",
            type_guid="C12A7328-F81F-11D2-BA4B-00A0C93EC93B",
            start_lba=slot4_start,
            end_lba=slot4_start + 4096 - 1,
            attributes=0,
            unique_guid="11111111-2222-3333-4444-555555555555",
        )
        layout.slots[4] = slot4
        write_gpt_layout(fp, total_sectors, layout)

    with disk_file.open("rb") as fp:
        # Both Primary and Backup GPT CRC32 verified inside read_gpt_layout
        reloaded = read_gpt_layout(fp, total_sectors)
        assert reloaded.disk_guid == orig_guid
        assert sorted(reloaded.slots.keys()) == [1, 2, 4]
        assert reloaded.slots[4].name == "SPARSE-4"
        assert reloaded.slots[4].unique_guid == "11111111-2222-3333-4444-555555555555"
        assert reloaded.slots[4].start_lba == slot4_start
        assert reloaded.slots[4].end_lba == slot4_start + 4096 - 1
        assert len(parse_gpt_table(fp, total_sectors)) == 3
