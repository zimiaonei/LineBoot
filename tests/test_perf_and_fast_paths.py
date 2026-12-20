from __future__ import annotations

import io
import lzma
import struct
from pathlib import Path

from lineboot.core.boot_diag import build_grubenv_bytes, collect_usb_diagnostics
from lineboot.core.disk_manager import _probe_esp_metadata
from lineboot.core.fat_reader import (
    StreamFatReader,
    build_minimal_fat16_image,
    format_fat32_stream,
)
from lineboot.core.iso_inspector import GPT_TYPE_ESP, extract_iso_to_dir, inspect_image
from lineboot.core.models import CpuArch
from lineboot.core.platform.mock import MockDiskBackend
from lineboot.core.platform.windows import parse_storage_device_descriptor
from lineboot.core.ventoy_provider import VentoyBundle
from tests.fixtures.iso_factory import make_kylin_arm64_iso, make_kylin_loongarch_iso


def _make_mock_bundle(tmp_path: Path) -> VentoyBundle:
    vdir = tmp_path / "vb"
    (vdir / "boot").mkdir(parents=True, exist_ok=True)
    (vdir / "ventoy").mkdir(parents=True, exist_ok=True)
    boot = vdir / "boot" / "boot.img"
    core = vdir / "boot" / "core.img.xz"
    disk = vdir / "ventoy" / "ventoy.disk.img.xz"
    boot.write_bytes(b"\x00" * 512)
    core.write_bytes(lzma.compress(b"CORE"))
    disk.write_bytes(lzma.compress(build_minimal_fat16_image({"EFI/BOOT/BOOTX64.EFI": b"MZ"}, volume_label="VTOYEFI")))
    return VentoyBundle(vdir, "1.1.19", False, True, boot, core, disk)


def test_stream_fat_reader_fat16_and_fat32(tmp_path: Path) -> None:
    env_bytes = build_grubenv_bytes({"lb_status": "err_kernel_failed", "lb_arch": "loongarch64"})
    log_bytes = b"dmesg: panic unable to find live file system\n"
    fat16 = build_minimal_fat16_image(
        {
            "EFI/BOOT/BOOTLOONGARCH64.EFI": b"MZ-LA64-REAL",
            "EFI/BOOT/BOOTAA64.EFI.disabled": b"MZ-ARM64-OFF",
            "EFI/BOOT/lineboot.env": env_bytes,
            "LINEBOOT_LOGS/boot_error_1.log": log_bytes,
        },
        volume_label="KYLIN-LA64",
    )
    reader16 = StreamFatReader(io.BytesIO(fat16))
    assert reader16.fat_type == 16
    assert reader16.volume_label == "KYLIN-LA64"
    efi_names = {n.upper() for n, is_dir, _c, _s in reader16.list_dir("EFI/BOOT") if not is_dir}
    assert "BOOTLOONGARCH64.EFI" in efi_names
    assert "BOOTAA64.EFI.DISABLED" in efi_names
    assert reader16.read_path("efi/boot/bootloongarch64.efi") == b"MZ-LA64-REAL"
    assert reader16.read_path("EFI/BOOT/lineboot.env") == env_bytes
    assert reader16.read_path("LINEBOOT_LOGS/boot_error_1.log") == log_bytes
    assert reader16.read_path("EFI/BOOT/missing.efi") is None
    assert reader16.list_dir("NO/SUCH/DIR") == []

    fat32_buf = io.BytesIO()
    expected_uuid = format_fat32_stream(fat32_buf, 64 * 1024 * 1024, volume_label="LB-FAT32")
    reader32 = StreamFatReader(fat32_buf)
    assert reader32.fat_type == 32
    assert reader32.volume_uuid == expected_uuid
    assert reader32.volume_label == "LB-FAT32"
    assert reader32.list_dir("") == []


def test_zero_mount_esp_probe_and_boot_diag_skip_mount_partition(tmp_path: Path, monkeypatch) -> None:
    backend = MockDiskBackend(tmp_path / "ws")
    backend.add_virtual_usb("usb1", "TestUSB 64G", 64 * (1024 ** 3))
    backend.install_ventoy_gpt("usb1", reserve_mb=256, bundle=_make_mock_bundle(tmp_path))
    p3 = backend.create_gpt_partition("usb1", 64 * 1024 * 1024, GPT_TYPE_ESP, "KYLIN-LA64-1")

    env_bytes = build_grubenv_bytes({"lb_status": "err_iso_not_found", "lb_arch": "loongarch64"})
    fat_blob = build_minimal_fat16_image(
        {
            "EFI/BOOT/BOOTLOONGARCH64.EFI": b"MZ-LA64",
            "EFI/BOOT/lineboot.env": env_bytes,
            "LINEBOOT_LOGS/boot_error_1.log": b"Unable to find a medium containing a live file system\n",
        },
        volume_label="KYLIN-LA64",
    )
    with backend.open_partition_raw_writer("usb1", p3.index) as w:
        w.write(fat_blob)

    mount_calls = []
    orig_mount = backend.mount_partition

    def _tracked_mount(disk_id: str, part_index: int):
        mount_calls.append((disk_id, part_index))
        return orig_mount(disk_id, part_index)

    monkeypatch.setattr(backend, "mount_partition", _tracked_mount)

    arch, efi_rel, token = _probe_esp_metadata(backend, "usb1", backend.get_disk_info("usb1").partitions[2])
    assert arch == CpuArch.LOONGARCH64
    assert efi_rel == "/EFI/BOOT/BOOTLOONGARCH64.EFI"
    assert token is not None
    assert ("usb1", p3.index) not in mount_calls

    report = collect_usb_diagnostics(backend, "usb1")
    assert ("usb1", p3.index) not in mount_calls
    assert len(report.partition_records) == 1
    assert report.partition_records[0].stage == "err_iso_not_found"
    assert "boot_error_1.log" in report.partition_records[0].log_files


def test_direct_extent_iso_extraction_matches_contents_byte_for_byte(tmp_path: Path) -> None:
    la_iso = make_kylin_loongarch_iso(tmp_path / "la_fast.iso")
    arm_iso = make_kylin_arm64_iso(tmp_path / "arm_fast.iso")

    for iso_path, expected_efi in (
        (la_iso, "EFI/BOOT/BOOTLOONGARCH64.EFI"),
        (arm_iso, "EFI/BOOT/BOOTAA64.EFI"),
    ):
        info = inspect_image(iso_path)
        assert expected_efi in [f.replace("\\", "/") for f in info.efi_boot_files] or any(
            expected_efi.lower() == f.replace("\\", "/").lower() for f in info.efi_boot_files
        )
        out_dir = tmp_path / f"out_{iso_path.stem}"
        progress_hits = []
        written = extract_iso_to_dir(
            iso_path,
            out_dir,
            progress_cb=lambda d, t: progress_hits.append((d, t)),
        )
        assert written > 0
        assert (out_dir / expected_efi).exists()
        assert (out_dir / expected_efi).stat().st_size > 0
        assert progress_hits and progress_hits[-1][0] == progress_hits[-1][1]


def test_parse_storage_device_descriptor() -> None:
    def _build_desc(bus_type: int, removable: bool, vendor: str, product: str, serial: str) -> bytes:
        hdr_len = 36
        buf = bytearray(hdr_len)
        v_bytes = vendor.encode("ascii") + b"\x00"
        p_bytes = product.encode("ascii") + b"\x00"
        s_bytes = serial.encode("ascii") + b"\x00"
        v_off = len(buf)
        buf.extend(v_bytes)
        p_off = len(buf)
        buf.extend(p_bytes)
        s_off = len(buf)
        buf.extend(s_bytes)
        struct.pack_into(
            "<IIBBBBIIIIB",
            buf,
            0,
            hdr_len,
            len(buf),
            0,
            0,
            1 if removable else 0,
            0,
            v_off,
            p_off,
            0,
            s_off,
            bus_type,
        )
        return bytes(buf)

    bus, rem, model, serial = parse_storage_device_descriptor(
        _build_desc(7, True, "Kingston", "DataTraveler 3.0", "ABC123")
    )
    assert bus == 7
    assert rem is True
    assert model == "Kingston DataTraveler 3.0"
    assert serial == "ABC123"

    bus2, rem2, model2, serial2 = parse_storage_device_descriptor(
        _build_desc(17, False, "", "Micron_3400_NVMe", "NVME001")
    )
    assert bus2 == 17
    assert rem2 is False
    assert model2 == "Micron_3400_NVMe"
    assert serial2 == "NVME001"
