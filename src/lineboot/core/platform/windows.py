from __future__ import annotations

import ctypes
import json
import os
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from contextlib import contextmanager

from lineboot.core.fat_reader import format_fat32_stream
from lineboot.core.iso_inspector import GPT_TYPE_ESP
from lineboot.core.models import DiskInfo, LocalVolumeInfo, PartitionInfo
from lineboot.core.platform.base import (
    DiskBackend,
    DiskOperationError,
    assert_safe_target_disk,
)
from lineboot.core.ventoy_native import (
    ALIGN_1MIB_SECTORS,
    GPT_RESERVED_SECTORS,
    SECTOR_SIZE,
    VTOYEFI_SECTORS,
    guid_str_to_mixed_endian_bytes,
)
from lineboot.core.ventoy_provider import VentoyBundle

# Win32 IOCTL codes
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
IOCTL_DISK_GET_DRIVE_LAYOUT_EX = 0x00070050
IOCTL_DISK_SET_DRIVE_LAYOUT_EX = 0x0007C054
IOCTL_DISK_UPDATE_PROPERTIES = 0x00070140
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_UNLOCK_VOLUME = 0x0009001C
FSCTL_DISMOUNT_VOLUME = 0x00090020
PARTITION_STYLE_GPT = 1
_CHUNK_SIZE = 4 * 1024 * 1024
_KERNEL32_CACHE = None


def _get_kernel32():
    """Return a WinDLL('kernel32', use_last_error=True) instance with exact 64-bit prototypes."""
    global _KERNEL32_CACHE
    if _KERNEL32_CACHE is not None:
        return _KERNEL32_CACHE
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.SetFilePointerEx.restype = wintypes.BOOL
    k32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_longlong,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.ReadFile.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WriteFile.restype = wintypes.BOOL
    k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.FlushFileBuffers.restype = wintypes.BOOL
    k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _KERNEL32_CACHE = k32
    return k32


class _WinGUID(ctypes.Structure):
    _fields_ = [("raw", ctypes.c_ubyte * 16)]


class _PARTITION_INFORMATION_MBR(ctypes.Structure):
    _fields_ = [
        ("PartitionType", ctypes.c_ubyte),
        ("BootIndicator", ctypes.c_ubyte),
        ("RecognizedPartition", ctypes.c_ubyte),
        ("HiddenSectors", wintypes.DWORD),
        ("PartitionId", _WinGUID),
    ]


class _PARTITION_INFORMATION_GPT(ctypes.Structure):
    _fields_ = [
        ("PartitionType", _WinGUID),
        ("PartitionId", _WinGUID),
        ("Attributes", ctypes.c_uint64),
        ("Name", ctypes.c_wchar * 36),
    ]


class _PARTITION_INFORMATION_UNION(ctypes.Union):
    _fields_ = [
        ("Mbr", _PARTITION_INFORMATION_MBR),
        ("Gpt", _PARTITION_INFORMATION_GPT),
    ]


class PARTITION_INFORMATION_EX(ctypes.Structure):
    _fields_ = [
        ("PartitionStyle", wintypes.DWORD),
        ("_pad0", wintypes.DWORD),
        ("StartingOffset", ctypes.c_int64),
        ("PartitionLength", ctypes.c_int64),
        ("PartitionNumber", wintypes.DWORD),
        ("RewritePartition", ctypes.c_ubyte),
        ("IsServicePartition", ctypes.c_ubyte),
        ("_pad1", ctypes.c_uint16),
        ("Info", _PARTITION_INFORMATION_UNION),
    ]


class _DRIVE_LAYOUT_INFORMATION_GPT(ctypes.Structure):
    _fields_ = [
        ("DiskId", _WinGUID),
        ("StartingUsableOffset", ctypes.c_int64),
        ("UsableLength", ctypes.c_int64),
        ("MaxPartitionCount", wintypes.DWORD),
        ("_pad0", wintypes.DWORD),
    ]


class DRIVE_LAYOUT_HEADER_EX(ctypes.Structure):
    _fields_ = [
        ("PartitionStyle", wintypes.DWORD),
        ("PartitionCount", wintypes.DWORD),
        ("Gpt", _DRIVE_LAYOUT_INFORMATION_GPT),
    ]


def _ensure_list(obj) -> List[dict]:
    if obj is None:
        return []
    if isinstance(obj, dict):
        return [obj]
    if isinstance(obj, list):
        return obj
    return []


def _norm_bus_type(raw) -> str:
    if isinstance(raw, int):
        # MSFT_Disk BusType enum: 7 = USB
        return "USB" if raw == 7 else str(raw)
    return str(raw or "").strip().upper()


def parse_windows_disks_json(
    disks_json: str,
    partitions_json: str = "[]",
    volumes_json: str = "[]",
) -> List[DiskInfo]:
    """Parse PowerShell Get-Disk / Get-Partition / Get-Volume JSON and return safe USB disks only."""
    disks_raw = _ensure_list(json.loads(disks_json or "[]"))
    parts_raw = _ensure_list(json.loads(partitions_json or "[]"))
    vols_raw = _ensure_list(json.loads(volumes_json or "[]"))

    vol_by_letter: Dict[str, dict] = {}
    for v in vols_raw:
        dl = str(v.get("DriveLetter") or "").strip().upper().rstrip(":")
        if dl:
            vol_by_letter[dl] = v

    parts_by_disk: Dict[int, List[PartitionInfo]] = {}
    for p in parts_raw:
        dn = int(p.get("DiskNumber", -1))
        if dn < 0:
            continue
        pnum = int(p.get("PartitionNumber", 0))
        offset = int(p.get("Offset", 0) or 0)
        size = int(p.get("Size", 0) or 0)
        dl = str(p.get("DriveLetter") or "").strip().upper().rstrip(":\x00 ")
        vol = vol_by_letter.get(dl, {})
        mp = f"{dl}:\\" if dl and dl.isalpha() and len(dl) == 1 else None
        parts_by_disk.setdefault(dn, []).append(
            PartitionInfo(
                index=pnum,
                start_lba=offset // SECTOR_SIZE,
                sector_count=size // SECTOR_SIZE,
                size_bytes=size,
                type_guid=str(p.get("GptType") or "").strip("{}").upper(),
                name=str(vol.get("FileSystemLabel") or ""),
                fs_type=str(vol.get("FileSystem") or ""),
                label=str(vol.get("FileSystemLabel") or ""),
                mountpoint=mp,
            )
        )

    result: List[DiskInfo] = []
    for d in disks_raw:
        num = int(d.get("Number", -1))
        bus = _norm_bus_type(d.get("BusType"))
        is_sys = bool(d.get("IsSystem", False))
        is_boot = bool(d.get("IsBoot", False))
        if is_sys or is_boot or bus != "USB":
            continue
        model = str(d.get("FriendlyName") or d.get("Model") or f"USB Disk {num}").strip()
        serial = str(d.get("SerialNumber") or "").strip()
        size = int(d.get("Size", 0) or 0)
        plist = sorted(parts_by_disk.get(num, []), key=lambda x: x.index)
        result.append(
            DiskInfo(
                disk_id=f"win-disk-{num}",
                device_path=rf"\\.\PhysicalDrive{num}",
                model=model,
                serial=serial,
                size_bytes=size,
                bus_type=bus,
                is_removable_usb=True,
                is_system=False,
                is_boot=False,
                partitions=plist,
            )
        )
    return result


def parse_windows_backup_volumes_json(
    logical_json: str,
    os_drive: str = "C:",
) -> List[LocalVolumeInfo]:
    """Parse PowerShell Win32_LogicalDisk / DiskNumber JSON for auto-backup candidates."""
    os_norm = os_drive.strip().upper().rstrip("\\")
    rows = _ensure_list(json.loads(logical_json or "[]"))
    out: List[LocalVolumeInfo] = []
    for r in rows:
        dev_id = str(r.get("DeviceID") or "").strip().upper()
        if not dev_id:
            continue
        drive_type = int(r.get("DriveType", 0) or 0)  # 3 = Local Fixed Disk
        is_fixed = drive_type == 3
        total = int(r.get("Size", 0) or 0)
        free = int(r.get("FreeSpace", 0) or 0)
        dn = r.get("DiskNumber")
        disk_id = f"win-disk-{int(dn)}" if dn is not None else f"win-vol-{dev_id}"
        out.append(
            LocalVolumeInfo(
                mountpoint=Path(dev_id + "\\"),
                disk_id=disk_id,
                label=str(r.get("VolumeName") or ""),
                total_bytes=total,
                free_bytes=free,
                is_system_drive=(dev_id == os_norm),
                is_fixed=is_fixed,
                is_readonly=bool(r.get("IsReadOnly", False)),
            )
        )
    return out


def relaunch_as_admin(extra_args: Optional[List[str]] = None) -> bool:
    """Request UAC elevation on Windows via ShellExecuteW('runas')."""
    if os.name != "nt":
        return False
    params_list = list(extra_args if extra_args is not None else sys.argv[1:])
    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = " ".join(f'"{a}"' if " " in a else a for a in params_list)
    else:
        exe = sys.executable
        script_args = ["-m", "lineboot"] + params_list
        params = " ".join(f'"{a}"' if " " in a else a for a in script_args)
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    return rc > 32


def _run_powershell(script: str, timeout: int = 60) -> str:
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise DiskOperationError(f"PowerShell failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout.strip()


def _parse_fat32_volume_uuid(vbr: bytes) -> Optional[str]:
    if len(vbr) < 90 or b"FAT32" not in vbr[82:90]:
        return None
    serial = struct.unpack_from("<I", vbr, 67)[0]
    if serial == 0:
        return None
    return f"{(serial >> 16) & 0xFFFF:04X}-{serial & 0xFFFF:04X}"


def _disk_num_from_id(disk_id: str) -> int:
    if not disk_id.startswith("win-disk-"):
        raise DiskOperationError(f"Invalid Windows disk_id: {disk_id}")
    return int(disk_id[len("win-disk-") :])


def parse_windows_supported_size_json(json_str: str) -> Tuple[int, int]:
    """Parse Get-PartitionSupportedSize JSON output and return (size_min, size_max) in bytes."""
    data = json.loads(json_str or "{}")
    if isinstance(data, list):
        data = data[0] if data else {}
    size_min = int(data.get("SizeMin", 0) or 0)
    size_max = int(data.get("SizeMax", 0) or 0)
    return size_min, size_max


def build_ventoy_win_cli_args(
    cli_exe: Path,
    disk_num: int,
    reserve_mb: int,
    fs: str = "NTFS",
) -> List[str]:
    """Build official Ventoy2Disk.exe VTOYCLI argument list."""
    return [
        str(cli_exe),
        "VTOYCLI",
        "/I",
        f"/PhyDrive:{disk_num}",
        "/GPT",
        f"/FS:{fs.upper()}",
        f"/R:{int(max(0, reserve_mb))}",
    ]


def _align_up_1mib_bytes(n: int) -> int:
    mib = 1024 * 1024
    if n <= 0:
        return 0
    return ((n + mib - 1) // mib) * mib


def _is_vtoyefi_part(part: PartitionInfo) -> bool:
    return (
        part.label.upper() == "VTOYEFI"
        or part.name.upper() == "VTOYEFI"
        or (part.size_bytes == VTOYEFI_SECTORS * SECTOR_SIZE and part.type_guid.upper() == GPT_TYPE_ESP.upper())
    )


class WindowsDiskBackend(DiskBackend):
    """Real Windows disk backend using CIM queries, Ventoy2Disk CLI, and Win32 IOCTLs."""

    _ventoy_cli_lock = threading.Lock()

    def is_elevated(self) -> bool:
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def list_usb_disks(self) -> List[DiskInfo]:
        disks_json = _run_powershell(
            "Get-Disk | Select-Object Number,FriendlyName,SerialNumber,Size,BusType,IsSystem,IsBoot | ConvertTo-Json -Compress"
        )
        parts_json = _run_powershell(
            "Get-Partition | Select-Object DiskNumber,PartitionNumber,Offset,Size,DriveLetter,GptType | ConvertTo-Json -Compress"
        )
        vols_json = _run_powershell(
            "Get-Volume | Select-Object DriveLetter,FileSystemLabel,FileSystem | ConvertTo-Json -Compress"
        )
        disks = parse_windows_disks_json(disks_json, parts_json, vols_json)
        if self.is_elevated():
            k32 = _get_kernel32()
            for disk in disks:
                try:
                    disk_num = _disk_num_from_id(disk.disk_id)
                    handle = self._open_disk_handle(disk_num, write=False)
                    try:
                        _buf, _hdr, entries = self._get_drive_layout_buffer(handle)
                        gpt_names = {
                            int(e.PartitionNumber): str(e.Info.Gpt.Name).split("\x00", 1)[0].strip()
                            for e in entries
                            if e.PartitionStyle == PARTITION_STYLE_GPT
                        }
                    finally:
                        k32.CloseHandle(handle)
                    for part in disk.partitions:
                        gname = gpt_names.get(part.index, "")
                        if gname and (not part.name or part.name != gname):
                            part.name = gname
                except Exception:
                    continue
        return disks

    def get_disk_info(self, disk_id: str) -> DiskInfo:
        for d in self.list_usb_disks():
            if d.disk_id == disk_id:
                return d
        raise DiskOperationError(f"未找到安全的 USB 目标盘: {disk_id}")

    def list_local_backup_volumes(self) -> List[LocalVolumeInfo]:
        script = (
            "$rows = Get-CimInstance Win32_LogicalDisk | ForEach-Object {"
            "  $dl = $_.DeviceID.TrimEnd(':');"
            "  $dn = $null;"
            "  try { $p = Get-Partition -DriveLetter $dl -ErrorAction Stop; $dn = $p.DiskNumber } catch {};"
            "  [PSCustomObject]@{ DeviceID=$_.DeviceID; DriveType=$_.DriveType; Size=$_.Size; FreeSpace=$_.FreeSpace; VolumeName=$_.VolumeName; DiskNumber=$dn; IsReadOnly=$false }"
            "}; $rows | ConvertTo-Json -Compress"
        )
        out = _run_powershell(script)
        os_drive = os.environ.get("SystemDrive", "C:")
        return parse_windows_backup_volumes_json(out, os_drive=os_drive)

    def _open_disk_handle(self, disk_num: int, write: bool = False):
        k32 = _get_kernel32()
        access = GENERIC_READ | (GENERIC_WRITE if write else 0)
        handle = k32.CreateFileW(
            rf"\\.\PhysicalDrive{disk_num}",
            access,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        invalid_handle = wintypes.HANDLE(-1).value
        if handle is None or handle == invalid_handle or handle == -1:
            err = ctypes.get_last_error()
            raise DiskOperationError(f"无法打开物理盘 {disk_num} (Win32 Error {err})，请确认已以管理员权限运行")
        return handle

    @contextmanager
    def _lock_and_dismount_disk_volumes(self, disk: DiskInfo):
        k32 = _get_kernel32()
        invalid_handle = wintypes.HANDLE(-1).value
        locked_handles: List[Tuple[str, object]] = []
        try:
            for part in disk.partitions:
                if not part.mountpoint:
                    continue
                dl = str(part.mountpoint).strip().rstrip(":\\")
                if len(dl) != 1 or not dl.isalpha():
                    continue
                vol_path = rf"\\.\{dl.upper()}:"
                vh = k32.CreateFileW(
                    vol_path,
                    GENERIC_READ | GENERIC_WRITE,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None,
                    OPEN_EXISTING,
                    0,
                    None,
                )
                if vh is None or vh == invalid_handle or vh == -1:
                    continue
                ret = wintypes.DWORD(0)
                k32.DeviceIoControl(vh, FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
                k32.DeviceIoControl(vh, FSCTL_DISMOUNT_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
                locked_handles.append((vol_path, vh))
            yield
        finally:
            for _vol_path, vh in locked_handles:
                ret = wintypes.DWORD(0)
                k32.DeviceIoControl(vh, FSCTL_UNLOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
                k32.CloseHandle(vh)

    def read_partition_header(
        self, disk_id: str, partition: PartitionInfo, num_bytes: int = 4096
    ) -> bytes:
        k32 = _get_kernel32()
        disk_num = _disk_num_from_id(disk_id)
        aligned_len = ((num_bytes + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
        handle = self._open_disk_handle(disk_num, write=False)
        try:
            offset = ctypes.c_longlong(partition.start_lba * SECTOR_SIZE)
            k32.SetFilePointerEx(handle, offset, None, 0)
            buf = ctypes.create_string_buffer(aligned_len)
            read_n = wintypes.DWORD(0)
            ok = k32.ReadFile(handle, buf, aligned_len, ctypes.byref(read_n), None)
            if not ok:
                return b""
            return buf.raw[:num_bytes]
        finally:
            k32.CloseHandle(handle)

    def install_ventoy_gpt(
        self,
        disk_id: str,
        reserve_mb: int,
        bundle: VentoyBundle,
        progress_cb: Optional[Callable[[float, str], None]] = None,
    ) -> None:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        if not bundle.has_windows_cli:
            raise DiskOperationError("当前 Ventoy 核心包缺少 Ventoy2Disk.exe")

        disk_num = _disk_num_from_id(disk_id)
        cli_exe = bundle.root_dir / "Ventoy2Disk.exe"
        done_file = bundle.root_dir / "cli_done.txt"
        log_file = bundle.root_dir / "cli_log.txt"

        with self._ventoy_cli_lock:
            if done_file.exists():
                done_file.unlink()
            if log_file.exists():
                log_file.unlink()

            cmd = build_ventoy_win_cli_args(cli_exe, disk_num, reserve_mb, fs="NTFS")
            if progress_cb:
                progress_cb(0.1, "正在调用 Ventoy2Disk 初始化 GPT (NTFS)")
            proc = subprocess.Popen(cmd, cwd=str(bundle.root_dir))
            timeout_s = 180
            start = time.time()
            while time.time() - start < timeout_s:
                if done_file.exists():
                    break
                if proc.poll() is not None and done_file.exists():
                    break
                time.sleep(0.5)
            if not done_file.exists():
                proc.terminate()
                raise DiskOperationError("Ventoy2Disk.exe CLI 超时未返回结果")
            result_txt = done_file.read_text(encoding="utf-8", errors="ignore").strip()
            if result_txt != "0":
                detail = log_file.read_text(encoding="utf-8", errors="ignore")[-400:] if log_file.exists() else ""
                raise DiskOperationError(f"Ventoy 安装失败 (cli_done={result_txt}): {detail}")
        time.sleep(0.5)
        disk_after = self.get_disk_info(disk_id)
        p1 = next((p for p in disk_after.partitions if p.index == 1), None)
        if p1 is not None and p1.fs_type.upper() != "NTFS":
            _run_powershell(
                f"Format-Volume -Partition (Get-Partition -DiskNumber {disk_num} -PartitionNumber 1) "
                "-FileSystem NTFS -NewFileSystemLabel 'Ventoy' -AllocationUnitSize 4096 -Confirm:$false -Force | Out-Null",
                timeout=120,
            )
            time.sleep(0.5)
        if progress_cb:
            progress_cb(1.0, "Ventoy GPT (NTFS) 安装完成")

    def toggle_vtoyefi_arm64(self, disk_id: str, disable: bool) -> bool:
        mp = self.mount_partition(disk_id, 2)
        try:
            efi_dir = mp / "EFI" / "BOOT"
            active = efi_dir / "BOOTAA64.EFI"
            disabled = efi_dir / "BOOTAA64.EFI.disabled"
            if disable:
                if active.exists():
                    if disabled.exists():
                        disabled.unlink()
                    active.rename(disabled)
                return True
            if disabled.exists():
                if active.exists():
                    active.unlink()
                disabled.rename(active)
            return True
        finally:
            self.unmount_partition(disk_id, 2, mp)

    def get_vtoyefi_arm64_disabled(self, disk_id: str) -> bool:
        mp = self.mount_partition(disk_id, 2)
        try:
            efi_dir = mp / "EFI" / "BOOT"
            return (efi_dir / "BOOTAA64.EFI.disabled").exists() and not (
                efi_dir / "BOOTAA64.EFI"
            ).exists()
        finally:
            self.unmount_partition(disk_id, 2, mp)

    def _get_drive_layout_buffer(self, handle) -> Tuple[ctypes.Array, DRIVE_LAYOUT_HEADER_EX, List[PARTITION_INFORMATION_EX]]:
        k32 = _get_kernel32()
        buf_size = ctypes.sizeof(DRIVE_LAYOUT_HEADER_EX) + 128 * ctypes.sizeof(PARTITION_INFORMATION_EX)
        buf = ctypes.create_string_buffer(buf_size)
        ret = wintypes.DWORD(0)
        ok = k32.DeviceIoControl(
            handle, IOCTL_DISK_GET_DRIVE_LAYOUT_EX, None, 0, buf, buf_size, ctypes.byref(ret), None
        )
        if not ok:
            raise DiskOperationError(f"IOCTL_DISK_GET_DRIVE_LAYOUT_EX 失败 ({ctypes.get_last_error()})")
        hdr = DRIVE_LAYOUT_HEADER_EX.from_buffer_copy(buf, 0)
        base = ctypes.sizeof(DRIVE_LAYOUT_HEADER_EX)
        psize = ctypes.sizeof(PARTITION_INFORMATION_EX)
        entries = []
        for i in range(hdr.PartitionCount):
            p = PARTITION_INFORMATION_EX.from_buffer_copy(buf, base + i * psize)
            if p.PartitionNumber > 0 and p.PartitionLength > 0:
                entries.append(p)
        return buf, hdr, entries

    def _write_drive_layout(self, handle, hdr: DRIVE_LAYOUT_HEADER_EX, entries: List[PARTITION_INFORMATION_EX]) -> None:
        k32 = _get_kernel32()
        hdr.PartitionStyle = PARTITION_STYLE_GPT
        hdr.PartitionCount = len(entries)
        base = ctypes.sizeof(DRIVE_LAYOUT_HEADER_EX)
        psize = ctypes.sizeof(PARTITION_INFORMATION_EX)
        total_len = base + max(4, len(entries)) * psize
        out_buf = ctypes.create_string_buffer(total_len)
        ctypes.memmove(out_buf, ctypes.byref(hdr), base)
        for idx, ent in enumerate(entries):
            ctypes.memmove(ctypes.addressof(out_buf) + base + idx * psize, ctypes.byref(ent), psize)
        ret = wintypes.DWORD(0)
        ok = k32.DeviceIoControl(
            handle, IOCTL_DISK_SET_DRIVE_LAYOUT_EX, out_buf, total_len, None, 0, ctypes.byref(ret), None
        )
        if not ok:
            raise DiskOperationError(f"IOCTL_DISK_SET_DRIVE_LAYOUT_EX 失败 ({ctypes.get_last_error()})")
        k32.DeviceIoControl(
            handle, IOCTL_DISK_UPDATE_PROPERTIES, None, 0, None, 0, ctypes.byref(ret), None
        )

    def _write_raw_disk_offset(self, handle, byte_offset: int, data: bytes) -> None:
        k32 = _get_kernel32()
        ok_seek = k32.SetFilePointerEx(handle, ctypes.c_longlong(byte_offset), None, 0)
        if not ok_seek:
            raise DiskOperationError(f"SetFilePointerEx 失败 ({ctypes.get_last_error()})")
        view = memoryview(data)
        pos = 0
        while pos < len(data):
            chunk = bytes(view[pos : pos + _CHUNK_SIZE])
            written = wintypes.DWORD(0)
            ok = k32.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), None)
            if not ok or written.value == 0:
                raise DiskOperationError(f"WriteFile 失败 ({ctypes.get_last_error()})")
            pos += written.value
        k32.FlushFileBuffers(handle)

    def create_gpt_partition(
        self,
        disk_id: str,
        size_bytes: int,
        type_guid: str,
        name: str,
        start_lba: Optional[int] = None,
    ) -> PartitionInfo:
        k32 = _get_kernel32()
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        disk_num = _disk_num_from_id(disk_id)
        handle = self._open_disk_handle(disk_num, write=True)
        try:
            _buf, hdr, entries = self._get_drive_layout_buffer(handle)
            usable_start = hdr.Gpt.StartingUsableOffset
            usable_end = hdr.Gpt.StartingUsableOffset + hdr.Gpt.UsableLength
            align = ALIGN_1MIB_SECTORS * SECTOR_SIZE
            aligned_size = max(align, ((size_bytes + align - 1) // align) * align)
            if start_lba is not None:
                start_off = start_lba * SECTOR_SIZE
                if start_off % align != 0:
                    raise DiskOperationError(f"分区起始扇区未按 1 MiB 对齐: {start_lba}")
                if start_off < usable_start or start_off + aligned_size > usable_end:
                    raise DiskOperationError(f"指定区间超出可用 GPT 范围，无法创建分区 {name}")
                for e in entries:
                    e_start = e.StartingOffset
                    e_end = e.StartingOffset + e.PartitionLength
                    if not (start_off + aligned_size <= e_start or start_off >= e_end):
                        raise DiskOperationError(f"指定区间与已有分区 {e.PartitionNumber} 重叠，无法创建 {name}")
                used_nums = {int(e.PartitionNumber) for e in entries}
                new_num = 3
                while new_num in used_nums:
                    new_num += 1
            else:
                last_end = max([e.StartingOffset + e.PartitionLength for e in entries], default=align)
                start_off = ((last_end + align - 1) // align) * align
                if start_off + aligned_size > usable_end:
                    raise DiskOperationError(f"磁盘末尾保留空间不足，无法创建分区 {name}")
                new_num = max([int(e.PartitionNumber) for e in entries], default=0) + 1
            ent = PARTITION_INFORMATION_EX()
            ent.PartitionStyle = PARTITION_STYLE_GPT
            ent.StartingOffset = start_off
            ent.PartitionLength = aligned_size
            ent.PartitionNumber = new_num
            ent.RewritePartition = 1
            ctypes.memmove(ent.Info.Gpt.PartitionType.raw, guid_str_to_mixed_endian_bytes(type_guid), 16)
            ctypes.memmove(ent.Info.Gpt.PartitionId.raw, os.urandom(16), 16)
            ent.Info.Gpt.Attributes = 0
            ent.Info.Gpt.Name = name[:36]
            entries.append(ent)
            self._write_drive_layout(handle, hdr, entries)
            time.sleep(0.8)
            return PartitionInfo(
                index=new_num,
                start_lba=start_off // SECTOR_SIZE,
                sector_count=aligned_size // SECTOR_SIZE,
                size_bytes=aligned_size,
                type_guid=type_guid.upper(),
                name=name[:36],
                fs_type="RAW",
                label="",
                mountpoint=None,
            )
        finally:
            k32.CloseHandle(handle)

    def delete_gpt_partition(self, disk_id: str, part_index: int) -> None:
        if part_index < 3:
            raise DiskOperationError(f"拒绝删除受保护的 Ventoy 核心分区 {part_index}")
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        disk_num = _disk_num_from_id(disk_id)
        try:
            _run_powershell(
                f"Remove-Partition -DiskNumber {disk_num} -PartitionNumber {part_index} -Confirm:$false",
                timeout=60,
            )
            time.sleep(0.5)
            return
        except DiskOperationError:
            pass
        k32 = _get_kernel32()
        with self._lock_and_dismount_disk_volumes(disk):
            handle = self._open_disk_handle(disk_num, write=True)
            try:
                _buf, hdr, entries = self._get_drive_layout_buffer(handle)
                kept = [e for e in entries if e.PartitionNumber != part_index]
                if len(kept) == len(entries):
                    raise DiskOperationError(f"未找到分区 {part_index}")
                for e in kept:
                    e.RewritePartition = 0
                self._write_drive_layout(handle, hdr, kept)
            finally:
                k32.CloseHandle(handle)
        time.sleep(0.5)

    def get_partition_shrink_min_bytes(self, disk_id: str, part_index: int) -> int:
        disk = self.get_disk_info(disk_id)
        part = next((p for p in disk.partitions if p.index == part_index), None)
        if part is None:
            raise DiskOperationError(f"未找到分区 {part_index}")
        if part.fs_type.upper() != "NTFS":
            raise DiskOperationError(f"仅支持无损压缩 NTFS 分区（当前为 {part.fs_type or '未知'}）")
        disk_num = _disk_num_from_id(disk_id)
        out = _run_powershell(
            f"Get-PartitionSupportedSize -DiskNumber {disk_num} -PartitionNumber {part_index} "
            "| Select-Object SizeMin,SizeMax | ConvertTo-Json -Compress",
            timeout=120,
        )
        size_min, _size_max = parse_windows_supported_size_json(out)
        if size_min <= 0:
            raise DiskOperationError("无法获取 NTFS 分区最小可压缩边界")
        return min(part.size_bytes, _align_up_1mib_bytes(size_min + 64 * 1024 * 1024))

    def shrink_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, shrink_bytes: int
    ) -> Tuple[PartitionInfo, PartitionInfo]:
        k32 = _get_kernel32()
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        mib = 1024 * 1024
        if shrink_bytes <= 0 or shrink_bytes % mib != 0:
            raise DiskOperationError("压缩大小必须为正的 1 MiB 整数倍")
        parts = {p.index: p for p in disk.partitions}
        if 1 not in parts or 2 not in parts:
            raise DiskOperationError("目标盘不是有效的 Ventoy GPT 启动盘")
        p1, p2 = parts[1], parts[2]
        if p1.fs_type.upper() != "NTFS":
            raise DiskOperationError(f"仅支持无损压缩 NTFS 主区（当前为 {p1.fs_type or '未知'}）")
        if not _is_vtoyefi_part(p2) or p2.start_lba != p1.start_lba + p1.sector_count:
            raise DiskOperationError("VTOYEFI 与 Ventoy 主区不相邻，无法安全无损压缩")

        min_bytes = self.get_partition_shrink_min_bytes(disk_id, 1)
        new_p1_bytes = p1.size_bytes - shrink_bytes
        if new_p1_bytes < max(min_bytes, 256 * mib):
            raise DiskOperationError(
                f"压缩后主区 {new_p1_bytes // mib} MiB 小于安全下限 {max(min_bytes, 256 * mib) // mib} MiB"
            )

        with self.open_partition_raw_reader(disk_id, 2) as r2:
            vtoyefi_blob = r2.read(p2.size_bytes)
        if len(vtoyefi_blob) != p2.size_bytes or vtoyefi_blob[510:512] != b"\x55\xAA":
            raise DiskOperationError("读取 VTOYEFI 镜像校验失败，已中止压缩以保护引导区")

        disk_num = _disk_num_from_id(disk_id)
        _run_powershell(
            f"Resize-Partition -DiskNumber {disk_num} -PartitionNumber 1 -Size {new_p1_bytes}",
            timeout=300,
        )
        time.sleep(0.5)

        handle_ro = self._open_disk_handle(disk_num, write=False)
        try:
            _buf, _hdr, ro_entries = self._get_drive_layout_buffer(handle_ro)
            p1_ent = next((e for e in ro_entries if e.PartitionNumber == 1), None)
            if p1_ent is None:
                raise DiskOperationError("压缩后未找到 Ventoy 主区表项")
            actual_p1_end_lba = (p1_ent.StartingOffset + p1_ent.PartitionLength) // SECTOR_SIZE - 1
        finally:
            k32.CloseHandle(handle_ro)

        old_p2_start_lba = p2.start_lba
        new_p2_start_lba = actual_p1_end_lba + 1
        non_overlapping = (new_p2_start_lba + p2.sector_count) <= old_p2_start_lba

        disk_cur = self.get_disk_info(disk_id)
        with self._lock_and_dismount_disk_volumes(disk_cur):
            handle = self._open_disk_handle(disk_num, write=True)
            try:
                _buf, hdr, entries = self._get_drive_layout_buffer(handle)
                for e in entries:
                    if e.PartitionNumber == 2:
                        e.StartingOffset = new_p2_start_lba * SECTOR_SIZE
                        e.PartitionLength = p2.size_bytes
                        e.RewritePartition = 1
                    else:
                        e.RewritePartition = 0
                if non_overlapping:
                    self._write_raw_disk_offset(handle, new_p2_start_lba * SECTOR_SIZE, vtoyefi_blob)
                    self._write_drive_layout(handle, hdr, entries)
                    self._write_raw_disk_offset(handle, old_p2_start_lba * SECTOR_SIZE, b"\x00" * 65536)
                else:
                    self._write_drive_layout(handle, hdr, entries)
                    self._write_raw_disk_offset(handle, new_p2_start_lba * SECTOR_SIZE, vtoyefi_blob)
            finally:
                k32.CloseHandle(handle)
        time.sleep(0.8)
        updated = self.get_disk_info(disk_id)
        up = {p.index: p for p in updated.partitions}
        return up[1], up[2]

    def expand_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, target_p2_end_lba: int
    ) -> Tuple[PartitionInfo, PartitionInfo]:
        k32 = _get_kernel32()
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        parts = {p.index: p for p in disk.partitions}
        if 1 not in parts or 2 not in parts:
            raise DiskOperationError("目标盘不是有效的 Ventoy GPT 启动盘")
        p1, p2 = parts[1], parts[2]
        if p1.fs_type.upper() != "NTFS":
            raise DiskOperationError(f"仅支持无损扩容 NTFS 主区（当前为 {p1.fs_type or '未知'}）")
        old_p2_start_lba = p2.start_lba
        old_p2_end_lba = p2.start_lba + p2.sector_count - 1
        if not _is_vtoyefi_part(p2) or old_p2_start_lba != p1.start_lba + p1.sector_count:
            raise DiskOperationError("VTOYEFI 与 Ventoy 主区不相邻，无法安全扩容")
        if target_p2_end_lba <= old_p2_end_lba:
            raise DiskOperationError("目标 VTOYEFI 结束位置必须大于当前位置")
        total_sectors = disk.size_bytes // SECTOR_SIZE
        usable_end_lba = total_sectors - GPT_RESERVED_SECTORS - 1
        new_p2_start_lba = target_p2_end_lba - p2.sector_count + 1
        if target_p2_end_lba > usable_end_lba:
            raise DiskOperationError("目标位置超出磁盘 GPT 可用末尾")
        for other in disk.partitions:
            if other.index >= 3:
                o_end = other.start_lba + other.sector_count - 1
                if not (target_p2_end_lba < other.start_lba or new_p2_start_lba > o_end):
                    raise DiskOperationError(f"扩容区间与分区 {other.name} 重叠")

        with self.open_partition_raw_reader(disk_id, 2) as r2:
            vtoyefi_blob = r2.read(p2.size_bytes)
        if len(vtoyefi_blob) != p2.size_bytes or vtoyefi_blob[510:512] != b"\x55\xAA":
            raise DiskOperationError("读取 VTOYEFI 镜像校验失败，已中止扩容以保护引导区")

        disk_num = _disk_num_from_id(disk_id)
        non_overlapping = new_p2_start_lba > old_p2_end_lba
        with self._lock_and_dismount_disk_volumes(disk):
            handle = self._open_disk_handle(disk_num, write=True)
            try:
                _buf, hdr, entries = self._get_drive_layout_buffer(handle)
                for e in entries:
                    if e.PartitionNumber == 2:
                        e.StartingOffset = new_p2_start_lba * SECTOR_SIZE
                        e.PartitionLength = p2.size_bytes
                        e.RewritePartition = 1
                    else:
                        e.RewritePartition = 0
                if non_overlapping:
                    self._write_raw_disk_offset(handle, new_p2_start_lba * SECTOR_SIZE, vtoyefi_blob)
                    self._write_drive_layout(handle, hdr, entries)
                    self._write_raw_disk_offset(handle, old_p2_start_lba * SECTOR_SIZE, b"\x00" * 65536)
                else:
                    self._write_drive_layout(handle, hdr, entries)
                    self._write_raw_disk_offset(handle, new_p2_start_lba * SECTOR_SIZE, vtoyefi_blob)
            finally:
                k32.CloseHandle(handle)
        time.sleep(0.8)
        new_p1_bytes = (new_p2_start_lba - p1.start_lba) * SECTOR_SIZE
        _run_powershell(
            f"Resize-Partition -DiskNumber {disk_num} -PartitionNumber 1 -Size {new_p1_bytes}",
            timeout=300,
        )
        time.sleep(0.5)
        updated = self.get_disk_info(disk_id)
        up = {p.index: p for p in updated.partitions}
        return up[1], up[2]

    def set_gpt_partition_type(
        self, disk_id: str, part_index: int, type_guid: str, name: Optional[str] = None
    ) -> None:
        k32 = _get_kernel32()
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        disk_num = _disk_num_from_id(disk_id)
        with self._lock_and_dismount_disk_volumes(disk):
            handle = self._open_disk_handle(disk_num, write=True)
            try:
                _buf, hdr, entries = self._get_drive_layout_buffer(handle)
                found = False
                for ent in entries:
                    if ent.PartitionNumber == part_index:
                        ctypes.memmove(
                            ent.Info.Gpt.PartitionType.raw, guid_str_to_mixed_endian_bytes(type_guid), 16
                        )
                        if name is not None:
                            ent.Info.Gpt.Name = name[:36]
                        ent.RewritePartition = 1
                        found = True
                        break
                if not found:
                    raise DiskOperationError(f"未找到分区 {part_index}")
                self._write_drive_layout(handle, hdr, entries)
            finally:
                k32.CloseHandle(handle)

    def format_fat32(self, disk_id: str, part_index: int, volume_label: str) -> Optional[str]:
        disk_num = _disk_num_from_id(disk_id)
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        safe_lbl = (volume_label or "LINEBOOT")[:11]
        try:
            _run_powershell(
                f"Format-Volume -Partition (Get-Partition -DiskNumber {disk_num} -PartitionNumber {part_index}) "
                f"-FileSystem FAT32 -NewFileSystemLabel '{safe_lbl}' -Confirm:$false -Force | Out-Null",
                timeout=120,
            )
            disk_after = self.get_disk_info(disk_id)
            part = next((p for p in disk_after.partitions if p.index == part_index), None)
            if part is not None:
                vbr = self.read_partition_header(disk_id, part, 512)
                return _parse_fat32_volume_uuid(vbr)
            return None
        except DiskOperationError:
            # Fallback to pure-Python FAT32 formatter directly onto partition byte range
            part = next((p for p in disk.partitions if p.index == part_index), None)
            if part is None:
                raise
            with self.open_partition_raw_writer(disk_id, part_index) as writer:
                vol_uuid = format_fat32_stream(writer, part.size_bytes, volume_label=safe_lbl)
            k32 = _get_kernel32()
            handle = self._open_disk_handle(disk_num, write=True)
            try:
                ret = wintypes.DWORD(0)
                k32.DeviceIoControl(
                    handle, IOCTL_DISK_UPDATE_PROPERTIES, None, 0, None, 0, ctypes.byref(ret), None
                )
            finally:
                k32.CloseHandle(handle)
            time.sleep(0.8)
            return vol_uuid

    def mount_partition(self, disk_id: str, part_index: int) -> Path:
        disk_num = _disk_num_from_id(disk_id)
        dl = _run_powershell(
            f"$p = Get-Partition -DiskNumber {disk_num} -PartitionNumber {part_index}; "
            "if (-not $p.DriveLetter) { "
            "  $used = (Get-Volume).DriveLetter | Where-Object { $_ }; "
            "  $free = [char[]](90..68) | Where-Object { $used -notcontains $_ } | Select-Object -First 1; "
            "  if (-not $free) { throw 'No free drive letter' }; "
            f"  Add-PartitionAccessPath -DiskNumber {disk_num} -PartitionNumber {part_index} -AccessPath \"${{free}}:\\\" | Out-Null; "
            "  $dl = $free "
            "} else { $dl = $p.DriveLetter }; "
            "for ($i = 0; $i -lt 25; $i++) { if (Test-Path \"${dl}:\\\") { break }; Start-Sleep -Milliseconds 200 }; "
            "Write-Output $dl"
        ).strip().rstrip(":\\")
        if not dl or len(dl) != 1:
            raise DiskOperationError(f"无法挂载磁盘 {disk_num} 分区 {part_index}")
        return Path(f"{dl}:\\")

    def unmount_partition(
        self, disk_id: str, part_index: int, mount_path: Optional[Path] = None
    ) -> None:
        if part_index == 1:
            return
        disk_num = _disk_num_from_id(disk_id)
        if mount_path is not None:
            dl = str(mount_path).strip().rstrip(":\\")
            if len(dl) == 1 and dl.isalpha():
                try:
                    _run_powershell(
                        f"Remove-PartitionAccessPath -DiskNumber {disk_num} -PartitionNumber {part_index} -AccessPath '{dl}:\\' -ErrorAction SilentlyContinue"
                    )
                except DiskOperationError:
                    pass

    def write_raw_partition(
        self,
        disk_id: str,
        part_index: int,
        src_path: Path,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_event=None,
    ) -> int:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        src = Path(src_path)
        total = src.stat().st_size
        done = 0
        with self.open_partition_raw_writer(disk_id, part_index) as writer, src.open("rb") as f_in:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("写入已取消")
                buf = f_in.read(_CHUNK_SIZE)
                if not buf:
                    break
                writer.write(buf)
                done += len(buf)
                if progress_cb:
                    progress_cb(done, total)
        return done

    @contextmanager
    def open_partition_raw_reader(self, disk_id: str, part_index: int):
        k32 = _get_kernel32()
        disk = self.get_disk_info(disk_id)
        part = next((p for p in disk.partitions if p.index == part_index), None)
        if part is None:
            raise DiskOperationError(f"未找到分区 {part_index}")
        disk_num = _disk_num_from_id(disk_id)
        handle = self._open_disk_handle(disk_num, write=False)
        try:
            yield _WinPartitionStream(handle, part.start_lba * SECTOR_SIZE, part.size_bytes, writable=False)
        finally:
            k32.CloseHandle(handle)

    @contextmanager
    def open_partition_raw_writer(self, disk_id: str, part_index: int):
        k32 = _get_kernel32()
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        part = next((p for p in disk.partitions if p.index == part_index), None)
        if part is None:
            raise DiskOperationError(f"未找到分区 {part_index}")
        disk_num = _disk_num_from_id(disk_id)
        with self._lock_and_dismount_disk_volumes(disk):
            handle = self._open_disk_handle(disk_num, write=True)
            try:
                yield _WinPartitionStream(handle, part.start_lba * SECTOR_SIZE, part.size_bytes, writable=True)
            finally:
                k32.CloseHandle(handle)

    def flush_disk(self, disk_id: str) -> None:
        k32 = _get_kernel32()
        disk_num = _disk_num_from_id(disk_id)
        handle = self._open_disk_handle(disk_num, write=True)
        try:
            k32.FlushFileBuffers(handle)
        finally:
            k32.CloseHandle(handle)


class _WinPartitionStream:
    """Sector-aligned Win32 PhysicalDrive sub-range stream."""

    def __init__(self, handle, base_offset: int, max_size: int, writable: bool) -> None:
        self._h = handle
        self._base = base_offset
        self._size = max_size
        self._pos = 0
        self._writable = writable

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self._pos = offset
        elif whence == 1:
            self._pos += offset
        elif whence == 2:
            self._pos = self._size + offset
        return self._pos

    def read(self, n: int = -1) -> bytes:
        k32 = _get_kernel32()
        rem = max(0, self._size - self._pos)
        want = rem if n < 0 else min(n, rem)
        if want == 0:
            return b""
        aligned = ((want + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
        k32.SetFilePointerEx(
            self._h, ctypes.c_longlong(self._base + self._pos), None, 0
        )
        buf = ctypes.create_string_buffer(aligned)
        read_n = wintypes.DWORD(0)
        ok = k32.ReadFile(self._h, buf, aligned, ctypes.byref(read_n), None)
        if not ok:
            raise OSError(f"ReadFile failed ({ctypes.get_last_error()})")
        out = buf.raw[:want]
        self._pos += len(out)
        return out

    def write(self, data: bytes) -> int:
        k32 = _get_kernel32()
        if not self._writable:
            raise OSError("Stream not writable")
        if self._pos + len(data) > self._size:
            raise OSError("Write exceeds partition boundary")
        pad = (-len(data)) % SECTOR_SIZE
        payload = data + (b"\x00" * pad if pad else b"")
        k32.SetFilePointerEx(
            self._h, ctypes.c_longlong(self._base + self._pos), None, 0
        )
        written = wintypes.DWORD(0)
        ok = k32.WriteFile(self._h, payload, len(payload), ctypes.byref(written), None)
        if not ok:
            raise OSError(f"WriteFile failed ({ctypes.get_last_error()})")
        self._pos += len(data)
        return len(data)

    def flush(self) -> None:
        if self._writable:
            _get_kernel32().FlushFileBuffers(self._h)
