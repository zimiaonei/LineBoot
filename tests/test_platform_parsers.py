from __future__ import annotations

import ctypes
import importlib.util
import io
import json
import os
import subprocess
import tarfile
from ctypes import wintypes
from pathlib import Path
import pytest

from lineboot.core.fat_reader import format_fat32_stream
from lineboot.core.models import DiskInfo
from lineboot.core.platform.base import UnsafeDiskError, assert_safe_target_disk
from lineboot.core.platform.linux import (
    build_partition_create_cmd,
    parse_lsblk_backup_volumes,
    parse_lsblk_usb_disks,
    parse_ntfsresize_min_bytes,
)
from lineboot.core.platform.windows import (
    PARTITION_INFORMATION_EX,
    WindowsDiskBackend,
    _get_kernel32,
    _hidden_subprocess_kwargs,
    _parse_fat32_volume_uuid,
    _run_powershell,
    build_ventoy_win_cli_args,
    parse_windows_backup_volumes_json,
    parse_windows_disks_json,
    parse_windows_supported_size_json,
)


def test_assert_safe_target_disk_guards() -> None:
    gb = 1024 ** 3
    sys_disk = DiskInfo("d0", "/dev/sda", "NVMe", "S", 512 * gb, "NVMe", False, True, True)
    with pytest.raises(UnsafeDiskError):
        assert_safe_target_disk(sys_disk)

    fixed = DiskInfo("d1", "/dev/sdb", "SATA", "S", 512 * gb, "SATA", False, False, False)
    with pytest.raises(UnsafeDiskError):
        assert_safe_target_disk(fixed)

    usb = DiskInfo("d2", "/dev/sdc", "USB", "S", 64 * gb, "USB", True, False, False)
    assert_safe_target_disk(usb)
    with pytest.raises(UnsafeDiskError):
        assert_safe_target_disk(usb, forbidden_disk_ids={"d2"})


def test_win32_partition_struct_size() -> None:
    # c_wchar is 2 bytes (UTF-16) on Windows and 4 bytes (UTF-32) on Linux; Name is 36 wchars.
    expected = 144 if ctypes.sizeof(ctypes.c_wchar) == 2 else 232
    assert ctypes.sizeof(PARTITION_INFORMATION_EX) == expected


def test_parse_windows_disks_json_filters_system_and_sata() -> None:
    disks = json.dumps(
        [
            {"Number": 0, "FriendlyName": "Samsung NVMe", "Size": 512000000000, "BusType": "NVMe", "IsSystem": True, "IsBoot": True},
            {"Number": 1, "FriendlyName": "WD Blue", "Size": 1000000000000, "BusType": "SATA", "IsSystem": False, "IsBoot": False},
            {"Number": 2, "FriendlyName": "SanDisk Ultra", "SerialNumber": "SD123", "Size": 64000000000, "BusType": 7, "IsSystem": False, "IsBoot": False},
            {"Number": 3, "FriendlyName": "Kingston DT", "SerialNumber": "KT456", "Size": 128000000000, "BusType": "USB", "IsSystem": False, "IsBoot": False},
        ]
    )
    parts = json.dumps(
        [
            {"DiskNumber": 2, "PartitionNumber": 1, "Offset": 1048576, "Size": 63000000000, "DriveLetter": "E", "GptType": "{EBD0A0A2-B9E5-4433-87C0-68B6B72699C7}"}
        ]
    )
    vols = json.dumps(
        [{"DriveLetter": "E", "FileSystemLabel": "DATA", "FileSystem": "exFAT"}]
    )
    res = parse_windows_disks_json(disks, parts, vols)
    assert [d.disk_id for d in res] == ["win-disk-2", "win-disk-3"]
    assert res[0].partitions[0].mountpoint == "E:\\"
    assert res[0].partitions[0].label == "DATA"

    bvols = parse_windows_backup_volumes_json(
        json.dumps([
            {"DeviceID": "C:", "DriveType": 3, "Size": 500000000000, "FreeSpace": 100000000000, "VolumeName": "OS", "DiskNumber": 0},
            {"DeviceID": "D:", "DriveType": 3, "Size": 1000000000000, "FreeSpace": 500000000000, "VolumeName": "DATA", "DiskNumber": 1},
        ])
    )
    assert bvols[0].is_system_drive is True
    assert bvols[1].is_system_drive is False
    assert bvols[1].is_fixed is True


def test_parse_lsblk_excludes_root_and_swap_even_if_rm_true() -> None:
    lsblk = {
        "blockdevices": [
            {
                "name": "sda",
                "path": "/dev/sda",
                "type": "disk",
                "tran": "usb",
                "rm": True,
                "size": 128000000000,
                "model": "BootableRootUSB",
                "children": [
                    {"name": "sda1", "type": "part", "mountpoint": "/boot/efi", "size": 536870912},
                    {"name": "sda2", "type": "part", "mountpoint": "/", "size": 120000000000},
                ],
            },
            {
                "name": "sdb",
                "path": "/dev/sdb",
                "type": "disk",
                "tran": "usb",
                "rm": True,
                "size": 64000000000,
                "model": "SwapBackingUSB",
                "children": [
                    {"name": "sdb1", "path": "/dev/sdb1", "type": "part", "size": 8000000000},
                ],
            },
            {
                "name": "sdc",
                "path": "/dev/sdc",
                "type": "disk",
                "tran": "usb",
                "rm": True,
                "size": 64000000000,
                "model": "SafeTarget1",
                "children": [
                    {"name": "sdc1", "type": "part", "start": 2048, "size": 63000000000, "fstype": "exfat", "label": "USB1", "mountpoint": "/media/u/USB1"},
                ],
            },
        ]
    }
    swaps = "Filename\tType\tSize\n/dev/sdb1\tpartition\t8000000\n"
    res = parse_lsblk_usb_disks(lsblk, swaps_text=swaps)
    assert [d.disk_id for d in res] == ["linux-sdc"]
    assert res[0].partitions[0].index == 1
    assert res[0].partitions[0].mountpoint == "/media/u/USB1"

    bvols = parse_lsblk_backup_volumes(lsblk, {"/": (120000000000, 60000000000)})
    assert len(bvols) == 1
    assert bvols[0].is_fixed is False  # /dev/sda has rm=True/tran=usb so not fixed


def test_build_partition_create_cmd_sgdisk_and_parted_fallback() -> None:
    cmd_sg = build_partition_create_cmd(
        "/dev/sdc", 3, 1024, 5120, "C12A7328-F81F-11D2-BA4B-00A0C93EC93B", "KYLIN-LA64-1", has_sgdisk=True
    )
    assert cmd_sg[0] == "sgdisk"
    assert "3:1024M:5120M" in cmd_sg

    cmd_pt = build_partition_create_cmd(
        "/dev/sdc", 3, 1024, 5120, "C12A7328-F81F-11D2-BA4B-00A0C93EC93B", "KYLIN-LA64-1", has_sgdisk=False
    )
    assert cmd_pt[0] == "parted"
    assert "1024MiB" in cmd_pt and "5120MiB" in cmd_pt


def test_windows_kernel32_prototypes_and_ventoy_lock() -> None:
    assert hasattr(WindowsDiskBackend, "_ventoy_cli_lock")
    assert callable(getattr(WindowsDiskBackend._ventoy_cli_lock, "acquire", None))
    if os.name == "nt":
        k32 = _get_kernel32()
        assert k32.CreateFileW.restype == wintypes.HANDLE
        assert k32.CloseHandle.restype == wintypes.BOOL
        assert k32.DeviceIoControl.restype == wintypes.BOOL
        assert k32.ReadFile.restype == wintypes.BOOL
        assert k32.WriteFile.restype == wintypes.BOOL
        assert k32.SetFilePointerEx.restype == wintypes.BOOL
        assert k32.FlushFileBuffers.restype == wintypes.BOOL


def test_parse_fat32_volume_uuid_matches_format_fat32_stream() -> None:
    buf = io.BytesIO()
    expected_uuid = format_fat32_stream(buf, 64 * 1024 * 1024, volume_label="KYLIN-ARM-1")
    buf.seek(0)
    vbr = buf.read(512)
    assert _parse_fat32_volume_uuid(vbr) == expected_uuid
    assert _parse_fat32_volume_uuid(b"\x00" * 512) is None


def test_parse_ntfsresize_and_win_supported_size_and_cli_args() -> None:
    sample = (
        "ntfsresize v2021.8.22 (libntfs-3g)\n"
        "Device name        : /dev/sdb1\n"
        "Current volume size: 60000000000 bytes (60000 MB)\n"
        "You might resize at 1234567890 bytes or 1235 MB (freeing 58765 MB).\n"
    )
    assert parse_ntfsresize_min_bytes(sample) == 1234567890
    assert parse_ntfsresize_min_bytes("no resize hint") is None

    sz_min, sz_max = parse_windows_supported_size_json(
        json.dumps({"SizeMin": 5368709120, "SizeMax": 60000000000})
    )
    assert sz_min == 5368709120
    assert sz_max == 60000000000

    args = build_ventoy_win_cli_args(Path("Ventoy2Disk.exe"), 3, 4096, fs="NTFS")
    assert args == [
        "Ventoy2Disk.exe",
        "VTOYCLI",
        "/I",
        "/PhyDrive:3",
        "/GPT",
        "/FS:NTFS",
        "/R:4096",
    ]


def test_build_deb_control_includes_ntfs_3g(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    build_deb_py = project_root / "packaging" / "linux" / "build_deb.py"
    spec = importlib.util.spec_from_file_location("lineboot_build_deb_ntfs", str(build_deb_py))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    deb_path = mod.build_deb(project_root, tmp_path / "dist")
    raw = deb_path.read_bytes()
    assert raw.startswith(b"!<arch>\n")
    # Locate control.tar.gz inside ar archive
    pos = 8
    control_gz = None
    while pos + 60 <= len(raw):
        hdr = raw[pos : pos + 60].decode("ascii")
        name = hdr[:16].strip()
        size = int(hdr[48:58].strip())
        pos += 60
        data = raw[pos : pos + size]
        pos += size + (size % 2)
        if name == "control.tar.gz":
            control_gz = data
            break
    assert control_gz is not None
    with tarfile.open(fileobj=io.BytesIO(control_gz), mode="r:gz") as tf:
        fobj = tf.extractfile("./control")
        assert fobj is not None
        ctrl = fobj.read().decode("utf-8")
    assert "ntfs-3g" in ctrl


def test_windows_hidden_subprocess_kwargs_and_powershell_flags(monkeypatch) -> None:
    kwargs = _hidden_subprocess_kwargs()
    if os.name == "nt":
        assert kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW
        si = kwargs.get("startupinfo")
        assert si is not None
        assert si.wShowWindow == 0
        assert (si.dwFlags & subprocess.STARTF_USESHOWWINDOW) != 0

    captured = {}

    class _FakeProc:
        returncode = 0
        stdout = "ok\n"
        stderr = ""

    def _fake_run(cmd, **run_kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = run_kwargs
        return _FakeProc()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    out = _run_powershell("Write-Output ok")
    assert out == "ok"
    cmd = captured["cmd"]
    assert "-WindowStyle" in cmd
    idx = cmd.index("-WindowStyle")
    assert cmd[idx + 1] == "Hidden"
    if os.name == "nt":
        assert captured["kwargs"].get("creationflags") == subprocess.CREATE_NO_WINDOW
        assert captured["kwargs"].get("startupinfo") is not None
