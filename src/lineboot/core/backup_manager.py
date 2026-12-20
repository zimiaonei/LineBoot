from __future__ import annotations

import os
import re
import shutil
import struct
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

from lineboot.core.models import (
    BackupReceipt,
    DiskInfo,
    DiskScanReport,
    LocalVolumeInfo,
    PartitionScanKind,
    PartitionScanResult,
)

IGNORED_SYSTEM_ENTRIES = frozenset(
    {
        "System Volume Information",
        "$RECYCLE.BIN",
        "LOST.DIR",
        ".Trashes",
        ".Spotlight-V100",
        ".fseventsd",
    }
)
_IGNORED_LOWER = frozenset(x.lower() for x in IGNORED_SYSTEM_ENTRIES)

_BACKUP_COPY_CHUNK = 1024 * 1024


class BackupVerificationError(RuntimeError):
    """Raised when a pre-flash backup fails to copy or fails integrity verification."""


def probe_partition_header(header_bytes: bytes) -> str:
    """Identify filesystem or encryption signature from first >=4096 (or >=34816 for ISO) bytes."""
    if not header_bytes or all(b == 0 for b in header_bytes[: min(len(header_bytes), 4096)]):
        # Check if ISO9660 exists beyond first 4 KiB
        if len(header_bytes) >= 0x8006 and header_bytes[0x8001:0x8006] == b"CD001":
            return "iso9660"
        return "empty"
    if header_bytes[:6] == b"LUKS\xba\xbe":
        return "luks"
    if len(header_bytes) >= 11 and header_bytes[3:11] == b"-FVE-FS-":
        return "bitlocker"
    if len(header_bytes) >= 11 and header_bytes[3:11] == b"EXFAT   ":
        return "exfat"
    if len(header_bytes) >= 11 and header_bytes[3:11] == b"NTFS    ":
        return "ntfs"
    if len(header_bytes) >= 1082 and struct.unpack_from("<H", header_bytes, 1080)[0] == 0xEF53:
        return "ext4"
    if len(header_bytes) >= 0x8006 and header_bytes[0x8001:0x8006] == b"CD001":
        return "iso9660"
    if len(header_bytes) >= 90 and (
        b"FAT12" in header_bytes[54:62]
        or b"FAT16" in header_bytes[54:62]
        or b"FAT32" in header_bytes[82:90]
    ):
        return "fat"
    return "unknown"


def _walk_user_files(mount_root: Path) -> Tuple[int, int]:
    file_count = 0
    total_bytes = 0
    stack: List[Tuple[str, bool]] = [(str(mount_root), True)]
    while stack:
        cur_dir, is_root = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    if is_root and entry.name.lower() in _IGNORED_LOWER:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, False))
                        elif entry.is_file(follow_symlinks=False):
                            file_count += 1
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return file_count, total_bytes


def _is_previous_boot_media(label: str, name: str) -> bool:
    lbl = (label or "").upper()
    nm = (name or "").upper()
    if lbl == "VTOYEFI":
        return True
    if nm.startswith("LINEBOOT-"):
        return True
    return False


def scan_disk_data(backend, disk: DiskInfo) -> DiskScanReport:
    results: List[PartitionScanResult] = []
    has_readable = False
    has_unreadable = False
    total_files = 0
    total_bytes = 0

    for part in disk.partitions:
        if _is_previous_boot_media(part.label, part.name):
            results.append(
                PartitionScanResult(
                    partition=part,
                    kind=PartitionScanKind.PREVIOUS_BOOT_MEDIA,
                    detected_fs=part.fs_type or "efi",
                    note="启动引导分区",
                )
            )
            continue

        mount_ok = False
        if part.mountpoint:
            mp = Path(part.mountpoint)
            try:
                if mp.exists() and mp.is_dir():
                    fc, tb = _walk_user_files(mp)
                    mount_ok = True
                    if fc > 0:
                        has_readable = True
                        total_files += fc
                        total_bytes += tb
                        results.append(
                            PartitionScanResult(
                                partition=part,
                                kind=PartitionScanKind.READABLE_DATA,
                                file_count=fc,
                                total_bytes=tb,
                                detected_fs=part.fs_type,
                            )
                        )
                    else:
                        results.append(
                            PartitionScanResult(
                                partition=part,
                                kind=PartitionScanKind.EMPTY,
                                detected_fs=part.fs_type,
                            )
                        )
            except OSError:
                mount_ok = False

        if not mount_ok:
            try:
                hdr = backend.read_partition_header(disk.disk_id, part, 4096)
            except Exception:
                hdr = b""
            detected = probe_partition_header(hdr)
            if detected == "empty":
                results.append(
                    PartitionScanResult(
                        partition=part,
                        kind=PartitionScanKind.EMPTY,
                        detected_fs="empty",
                    )
                )
            else:
                has_unreadable = True
                note_map = {
                    "ext4": "Linux ext4 分区（当前系统无法直接备份）",
                    "bitlocker": "BitLocker 加密分区（无法直接备份）",
                    "luks": "LUKS 加密分区（无法直接备份）",
                    "iso9660": "ISO9660 原盘镜像分区（无法直接备份）",
                }
                results.append(
                    PartitionScanResult(
                        partition=part,
                        kind=PartitionScanKind.UNREADABLE_NONEMPTY,
                        detected_fs=detected,
                        note=note_map.get(detected, "非空或未识别分区（当前系统无法直接备份）"),
                    )
                )

    return DiskScanReport(
        disk=disk,
        partition_results=results,
        has_readable_data=has_readable,
        has_unreadable_nonempty=has_unreadable,
        total_files=total_files,
        total_bytes=total_bytes,
        needs_confirmation=has_readable or has_unreadable,
    )


def choose_auto_backup_root(
    volumes: List[LocalVolumeInfo],
    required_bytes: int,
    excluded_disk_ids: Set[str],
) -> Optional[LocalVolumeInfo]:
    min_free = int(required_bytes * 1.1) + (1024 ** 3)
    candidates = [
        v
        for v in volumes
        if v.is_fixed
        and not v.is_readonly
        and v.disk_id not in excluded_disk_ids
        and v.free_bytes >= min_free
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda v: (not v.is_system_drive, v.free_bytes), reverse=True)
    return candidates[0]


def build_backup_folder_name(prefix: str = "LineBoot_Backup", now: Optional[datetime] = None) -> str:
    ts = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    return f"{prefix}_{ts}"


def _path_is_within(child: Path, parent: Path) -> bool:
    try:
        child_r = child.resolve()
        parent_r = parent.resolve()
        return child_r == parent_r or str(child_r).startswith(str(parent_r).rstrip(os.sep) + os.sep)
    except OSError:
        return False


def validate_custom_backup_target(
    parent_dir: Path,
    folder_name: str,
    required_bytes: int,
    target_disks: List[DiskInfo],
) -> Tuple[bool, str]:
    clean_name = (folder_name or "").strip()
    if not clean_name:
        return False, "请输入备份文件夹名称"
    if any(sep in clean_name for sep in ("/", "\\", "..")) or clean_name in (".",):
        return False, "文件夹名称不能包含路径分隔符或 .."

    parent_path = Path(parent_dir)
    if not parent_path.exists() or not parent_path.is_dir():
        return False, "所选父目录不存在"

    for disk in target_disks:
        for part in disk.partitions:
            if not part.mountpoint:
                continue
            mp = Path(part.mountpoint)
            if _path_is_within(parent_path, mp):
                return False, f"不能备份到即将被擦除的目标 U 盘 ({mp}) 内"

    try:
        usage = shutil.disk_usage(str(parent_path))
    except OSError as exc:
        return False, f"无法读取目标目录剩余空间: {exc}"

    min_free = int(required_bytes * 1.1) + 256 * 1024 * 1024
    if usage.free < min_free:
        need_gb = min_free / (1024 ** 3)
        free_gb = usage.free / (1024 ** 3)
        return False, f"目标目录空间不足（可用 {free_gb:.2f} GB，建议至少 {need_gb:.2f} GB）"
    return True, "路径与空间校验通过"


def _safe_tag(text: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]", "_", (text or "").strip())
    return (cleaned[:32] or fallback)


def _copy_file_stream(src: Path, dst: Path, cancel_event=None) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    copied = 0
    with src.open("rb") as f_in, dst.open("wb") as f_out:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("备份已取消")
            buf = f_in.read(_BACKUP_COPY_CHUNK)
            if not buf:
                break
            f_out.write(buf)
            copied += len(buf)
        f_out.flush()
        os.fsync(f_out.fileno())
    return copied


def execute_verified_backup(
    reports: List[DiskScanReport],
    dest_folder: Path,
    progress_cb: Optional[Callable[[str, int, int, str], None]] = None,
    cancel_event=None,
) -> List[BackupReceipt]:
    """Copy readable data from every report's USB into dest_folder and verify counts & bytes."""
    dest_root = Path(dest_folder)
    dest_root.mkdir(parents=True, exist_ok=True)
    receipts: List[BackupReceipt] = []

    for idx, report in enumerate(reports, start=1):
        readable_parts = [
            pr for pr in report.partition_results if pr.kind == PartitionScanKind.READABLE_DATA
        ]
        if not readable_parts:
            receipts.append(
                BackupReceipt(
                    disk_id=report.disk.disk_id,
                    dest_folder=dest_root,
                    files_copied=0,
                    bytes_copied=0,
                    verified=True,
                )
            )
            continue

        disk_tag = f"{_safe_tag(report.disk.model, 'USB')}_{idx}"
        disk_dest = dest_root / disk_tag
        disk_dest.mkdir(parents=True, exist_ok=True)

        expected_files = sum(pr.file_count for pr in readable_parts)
        expected_bytes = sum(pr.total_bytes for pr in readable_parts)
        copied_files = 0
        copied_bytes = 0

        for pr in readable_parts:
            part = pr.partition
            if not part.mountpoint:
                raise BackupVerificationError(f"分区 {part.index} 挂载点丢失，无法备份")
            src_root = Path(part.mountpoint)
            part_label = _safe_tag(part.label or part.name, f"Part{part.index}")
            part_dest = disk_dest / f"Part{part.index}_{part_label}"
            part_dest.mkdir(parents=True, exist_ok=True)

            for cur_root, dirnames, filenames in os.walk(str(src_root)):
                if Path(cur_root).resolve() == src_root.resolve():
                    dirnames[:] = [d for d in dirnames if d.lower() not in _IGNORED_LOWER]
                rel_dir = Path(cur_root).relative_to(src_root)
                for fname in filenames:
                    if (
                        Path(cur_root).resolve() == src_root.resolve()
                        and fname.lower() in _IGNORED_LOWER
                    ):
                        continue
                    src_file = Path(cur_root) / fname
                    if not src_file.is_file():
                        continue
                    dst_file = part_dest / rel_dir / fname
                    try:
                        n = _copy_file_stream(src_file, dst_file, cancel_event=cancel_event)
                    except InterruptedError:
                        raise
                    except OSError as exc:
                        raise BackupVerificationError(f"备份文件失败 {src_file}: {exc}") from exc
                    copied_files += 1
                    copied_bytes += n
                    if progress_cb is not None:
                        progress_cb(report.disk.disk_id, copied_bytes, expected_bytes, fname)

        # Post-copy strong verification on destination tree
        actual_files, actual_bytes = _walk_user_files(disk_dest)
        if actual_files != expected_files or actual_bytes != expected_bytes:
            raise BackupVerificationError(
                f"备份校验失败 ({report.disk.model}): 预期 {expected_files} 个文件/{expected_bytes} B，"
                f"实际 {actual_files} 个文件/{actual_bytes} B"
            )

        receipts.append(
            BackupReceipt(
                disk_id=report.disk.disk_id,
                dest_folder=disk_dest,
                files_copied=actual_files,
                bytes_copied=actual_bytes,
                verified=True,
            )
        )
    return receipts
