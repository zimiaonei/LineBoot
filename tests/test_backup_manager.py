from __future__ import annotations

import struct
from datetime import datetime
from pathlib import Path
from typing import Dict

import pytest

from lineboot.core import backup_manager
from lineboot.core.backup_manager import (
    BackupVerificationError,
    build_backup_folder_name,
    choose_auto_backup_root,
    execute_verified_backup,
    probe_partition_header,
    scan_disk_data,
    validate_custom_backup_target,
)
from lineboot.core.models import (
    DiskInfo,
    LocalVolumeInfo,
    PartitionInfo,
    PartitionScanKind,
)


class _HeaderStubBackend:
    def __init__(self, headers: Dict[int, bytes]) -> None:
        self._headers = headers

    def read_partition_header(self, disk_id: str, partition: PartitionInfo, num_bytes: int = 4096) -> bytes:
        return self._headers.get(partition.index, b"\x00" * num_bytes)


def test_ignored_system_entries_classified_empty(tmp_path: Path) -> None:
    usb_mp = tmp_path / "usb_e"
    (usb_mp / "System Volume Information").mkdir(parents=True)
    (usb_mp / "System Volume Information" / "WPSettings.dat").write_bytes(b"1234")
    (usb_mp / "$RECYCLE.BIN").mkdir(parents=True)
    (usb_mp / "$RECYCLE.BIN" / "desktop.ini").write_bytes(b"abc")

    disk = DiskInfo(
        disk_id="usb1",
        device_path="/dev/sdb",
        model="SanDisk",
        serial="S1",
        size_bytes=64 * (1024 ** 3),
        bus_type="USB",
        is_removable_usb=True,
        is_system=False,
        is_boot=False,
        partitions=[
            PartitionInfo(1, 2048, 100000, 51200000, "", "Data", "FAT32", "USB", str(usb_mp))
        ],
    )
    report = scan_disk_data(_HeaderStubBackend({}), disk)
    assert report.has_readable_data is False
    assert report.has_unreadable_nonempty is False
    assert report.needs_confirmation is False
    assert report.partition_results[0].kind == PartitionScanKind.EMPTY


def test_probe_headers_and_unreadable_nonempty_detection() -> None:
    ext4_hdr = bytearray(4096)
    struct.pack_into("<H", ext4_hdr, 1080, 0xEF53)
    assert probe_partition_header(bytes(ext4_hdr)) == "ext4"

    bl_hdr = bytearray(4096)
    bl_hdr[3:11] = b"-FVE-FS-"
    assert probe_partition_header(bytes(bl_hdr)) == "bitlocker"

    luks_hdr = b"LUKS\xba\xbe" + b"\x00" * 4090
    assert probe_partition_header(luks_hdr) == "luks"

    iso_hdr = bytearray(0x8100)
    iso_hdr[0x8001:0x8006] = b"CD001"
    assert probe_partition_header(bytes(iso_hdr)) == "iso9660"

    assert probe_partition_header(b"\x00" * 4096) == "empty"

    disk = DiskInfo(
        disk_id="usb2",
        device_path=r"\\.\PhysicalDrive2",
        model="Kingston",
        serial="K1",
        size_bytes=64 * (1024 ** 3),
        bus_type="USB",
        is_removable_usb=True,
        is_system=False,
        is_boot=False,
        partitions=[
            PartitionInfo(1, 2048, 10000, 5120000, "", "", "", "", None),
            PartitionInfo(2, 20000, 10000, 5120000, "", "", "", "", None),
        ],
    )
    report = scan_disk_data(_HeaderStubBackend({1: bytes(ext4_hdr), 2: bytes(bl_hdr)}), disk)
    assert report.has_readable_data is False
    assert report.has_unreadable_nonempty is True
    assert report.needs_confirmation is True
    assert report.partition_results[0].kind == PartitionScanKind.UNREADABLE_NONEMPTY
    assert report.partition_results[0].detected_fs == "ext4"
    assert report.partition_results[1].detected_fs == "bitlocker"


def test_choose_auto_backup_root_priority_and_exclusion() -> None:
    gb = 1024 ** 3
    vols = [
        LocalVolumeInfo(Path("C:/"), "disk0", "OS", 500 * gb, 200 * gb, True, True, False),
        LocalVolumeInfo(Path("D:/"), "disk1", "DATA", 500 * gb, 80 * gb, False, True, False),
        LocalVolumeInfo(Path("E:/"), "usb1", "USB", 128 * gb, 120 * gb, False, False, False),
        LocalVolumeInfo(Path("F:/"), "usb2", "TARGET", 128 * gb, 120 * gb, False, True, False),
        LocalVolumeInfo(Path("G:/"), "disk2", "RO", 500 * gb, 400 * gb, False, True, True),
    ]
    picked = choose_auto_backup_root(vols, required_bytes=20 * gb, excluded_disk_ids={"usb2"})
    assert picked is not None
    assert picked.mountpoint == Path("D:/")

    # When D:\ is too small, fallback to system drive C:\
    picked_sys = choose_auto_backup_root(vols, required_bytes=100 * gb, excluded_disk_ids={"usb2"})
    assert picked_sys is not None
    assert picked_sys.mountpoint == Path("C:/")

    # When nothing fits
    assert choose_auto_backup_root(vols, required_bytes=300 * gb, excluded_disk_ids={"usb2"}) is None


def test_validate_custom_backup_target_rejects_loop(tmp_path: Path) -> None:
    usb_mp = tmp_path / "target_usb"
    nested = usb_mp / "sub"
    nested.mkdir(parents=True)
    disk = DiskInfo(
        disk_id="usb1",
        device_path=r"\\.\PhysicalDrive2",
        model="TestUSB",
        serial="T1",
        size_bytes=64 * (1024 ** 3),
        bus_type="USB",
        is_removable_usb=True,
        is_system=False,
        is_boot=False,
        partitions=[PartitionInfo(1, 2048, 10000, 5120000, "", "", "FAT32", "USB", str(usb_mp))],
    )
    ok, msg = validate_custom_backup_target(usb_mp, "backup1", 1024, [disk])
    assert ok is False
    assert "目标 U 盘" in msg

    ok_nested, _ = validate_custom_backup_target(nested, "backup1", 1024, [disk])
    assert ok_nested is False

    safe_dir = tmp_path / "local_backup_parent"
    safe_dir.mkdir()
    ok_safe, _ = validate_custom_backup_target(safe_dir, build_backup_folder_name(now=datetime(2026, 12, 20, 16, 30, 0)), 1024, [disk])
    assert ok_safe is True


def test_execute_verified_backup_and_mismatch_error(tmp_path: Path, monkeypatch) -> None:
    usb_mp = tmp_path / "usb_src"
    (usb_mp / "docs").mkdir(parents=True)
    (usb_mp / "docs" / "notes.txt").write_bytes(b"hello lineboot" * 100)
    (usb_mp / "photo.bin").write_bytes(b"\xAB" * 4096)
    (usb_mp / "System Volume Information").mkdir()
    (usb_mp / "System Volume Information" / "skip.dat").write_bytes(b"skip")

    disk = DiskInfo(
        disk_id="usb1",
        device_path="/dev/sdb",
        model="Lexar",
        serial="L1",
        size_bytes=64 * (1024 ** 3),
        bus_type="USB",
        is_removable_usb=True,
        is_system=False,
        is_boot=False,
        partitions=[PartitionInfo(1, 2048, 10000, 5120000, "", "", "exFAT", "WORK", str(usb_mp))],
    )
    report = scan_disk_data(_HeaderStubBackend({}), disk)
    assert report.has_readable_data is True
    assert report.total_files == 2

    dest = tmp_path / "backups" / "run1"
    receipts = execute_verified_backup([report], dest)
    assert len(receipts) == 1
    assert receipts[0].verified is True
    assert receipts[0].files_copied == 2
    assert receipts[0].bytes_copied == 1400 + 4096
    assert (receipts[0].dest_folder / "Part1_WORK" / "docs" / "notes.txt").exists()

    # Simulate silent truncation during copy -> must raise BackupVerificationError
    orig_copy = backup_manager._copy_file_stream

    def truncated_copy(src: Path, dst: Path, cancel_event=None) -> int:
        n = orig_copy(src, dst, cancel_event=cancel_event)
        if dst.name == "photo.bin":
            dst.write_bytes(b"bad")
            return 3
        return n

    monkeypatch.setattr(backup_manager, "_copy_file_stream", truncated_copy)
    with pytest.raises(BackupVerificationError, match="校验失败"):
        execute_verified_backup([report], tmp_path / "backups" / "run2")
