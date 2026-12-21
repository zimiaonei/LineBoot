from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from lineboot.core.fat_reader import StreamFatReader
from lineboot.core.iso_inspector import GPT_TYPE_ESP
from lineboot.core.models import DiskInfo, LocalVolumeInfo, PartitionInfo
from lineboot.core.platform.base import (
    DiskBackend,
    DiskOperationError,
    assert_safe_target_disk,
)
from lineboot.core.ventoy_native import (
    ALIGN_1MIB_SECTORS,
    GPT_ENTRY_COUNT,
    GPT_RESERVED_SECTORS,
    SECTOR_SIZE,
    VTOYEFI_SECTORS,
    GptPartitionSpec,
    install_ventoy_gpt_native,
    read_gpt_layout,
    write_gpt_layout,
)
from lineboot.core.ventoy_provider import VentoyBundle

_CRITICAL_MOUNTS = frozenset({"/", "/boot", "/boot/efi", "/efi", "/home", "/usr", "/var"})
_CHUNK_SIZE = 8 * 1024 * 1024


def _parse_swap_devices(swaps_text: str) -> Set[str]:
    devices: Set[str] = set()
    for line in (swaps_text or "").splitlines()[1:]:
        parts = line.split()
        if parts and parts[0].startswith("/dev/"):
            devices.add(parts[0])
    return devices


def _node_has_critical_mount(node: dict, swap_devs: Set[str]) -> bool:
    dev_path = str(node.get("path") or f"/dev/{node.get('name', '')}")
    if dev_path in swap_devs:
        return True
    mp = str(node.get("mountpoint") or "")
    mps = node.get("mountpoints") or []
    all_mps = [mp] + [str(x) for x in mps if x]
    for m in all_mps:
        if m in _CRITICAL_MOUNTS or m == "[SWAP]":
            return True
    for child in node.get("children") or []:
        if _node_has_critical_mount(child, swap_devs):
            return True
    return False


def detect_system_backing_disks(lsblk_data: dict, swaps_text: str = "") -> Set[str]:
    """Return set of top-level disk names/paths backing /, /boot, /boot/efi, or swap."""
    swap_devs = _parse_swap_devices(swaps_text)
    blocked: Set[str] = set()
    for dev in lsblk_data.get("blockdevices") or []:
        if dev.get("type") != "disk":
            continue
        if _node_has_critical_mount(dev, swap_devs):
            name = str(dev.get("name") or "")
            path = str(dev.get("path") or f"/dev/{name}")
            if name:
                blocked.add(name)
            if path:
                blocked.add(path)
    return blocked


def parse_lsblk_usb_disks(lsblk_data: dict, swaps_text: str = "") -> List[DiskInfo]:
    """Parse lsblk --json -b output and return ONLY safe non-system removable USB disks."""
    blocked = detect_system_backing_disks(lsblk_data, swaps_text=swaps_text)
    out: List[DiskInfo] = []
    for dev in lsblk_data.get("blockdevices") or []:
        if dev.get("type") != "disk":
            continue
        name = str(dev.get("name") or "")
        path = str(dev.get("path") or f"/dev/{name}")
        if name in blocked or path in blocked:
            continue
        tran = str(dev.get("tran") or "").lower()
        rm = bool(dev.get("rm", False))
        if tran != "usb" and not (rm and tran in ("", "usb")):
            continue
        if tran != "usb":
            # Extra safety: require USB transport unless explicitly usb
            continue

        parts: List[PartitionInfo] = []
        for idx, child in enumerate(dev.get("children") or [], start=1):
            if child.get("type") != "part":
                continue
            cname = str(child.get("name") or "")
            part_num = idx
            digits = ""
            for ch in reversed(cname):
                if ch.isdigit():
                    digits = ch + digits
                else:
                    break
            if digits:
                part_num = int(digits)
            mps = child.get("mountpoints") or []
            mp = child.get("mountpoint") or (mps[0] if mps and mps[0] else None)
            parts.append(
                PartitionInfo(
                    index=part_num,
                    start_lba=int(child.get("start") or 0),
                    sector_count=int(child.get("size") or 0) // 512,
                    size_bytes=int(child.get("size") or 0),
                    type_guid=str(child.get("parttype") or "").upper(),
                    name=str(child.get("partlabel") or ""),
                    fs_type=str(child.get("fstype") or ""),
                    label=str(child.get("label") or ""),
                    mountpoint=str(mp) if mp else None,
                    uuid=str(child.get("uuid") or "") or None,
                )
            )
        out.append(
            DiskInfo(
                disk_id=f"linux-{name}",
                device_path=path,
                model=str(dev.get("model") or name).strip(),
                serial=str(dev.get("serial") or "").strip(),
                size_bytes=int(dev.get("size") or 0),
                bus_type="USB",
                is_removable_usb=True,
                is_system=False,
                is_boot=False,
                partitions=parts,
            )
        )
    return out


def parse_lsblk_backup_volumes(
    lsblk_data: dict,
    df_data: Dict[str, Tuple[int, int]],
) -> List[LocalVolumeInfo]:
    """Parse lsblk + df (mountpoint -> (total, free)) into LocalVolumeInfo candidates."""
    out: List[LocalVolumeInfo] = []
    for dev in lsblk_data.get("blockdevices") or []:
        if dev.get("type") != "disk":
            continue
        tran = str(dev.get("tran") or "").lower()
        is_fixed = tran != "usb" and not bool(dev.get("rm", False))
        disk_id = f"linux-{dev.get('name', '')}"
        nodes = [dev] + list(dev.get("children") or [])
        for node in nodes:
            mp = node.get("mountpoint")
            if not mp or mp == "[SWAP]":
                continue
            mp_str = str(mp)
            if mp_str not in df_data:
                continue
            total, free = df_data[mp_str]
            out.append(
                LocalVolumeInfo(
                    mountpoint=Path(mp_str),
                    disk_id=disk_id,
                    label=str(node.get("label") or ""),
                    total_bytes=total,
                    free_bytes=free,
                    is_system_drive=(mp_str in ("/", "/home")),
                    is_fixed=is_fixed,
                    is_readonly=bool(node.get("ro", False)),
                )
            )
    return out


def build_partition_create_cmd(
    device_path: str,
    part_index: int,
    start_mib: int,
    end_mib: int,
    type_guid: str,
    name: str,
    has_sgdisk: bool,
) -> List[str]:
    if has_sgdisk:
        return [
            "sgdisk",
            "-n",
            f"{part_index}:{start_mib}M:{end_mib}M",
            "-t",
            f"{part_index}:{type_guid}",
            "-c",
            f"{part_index}:{name[:36]}",
            device_path,
        ]
    # parted fallback (works out of the box on Kylin V10 / Loongnix even without gdisk)
    return [
        "parted",
        "-s",
        device_path,
        "mkpart",
        name[:36].replace(" ", "_"),
        f"{start_mib}MiB",
        f"{end_mib}MiB",
    ]


def _run_cmd(cmd: List[str], timeout: int = 120) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise DiskOperationError(f"命令失败 {' '.join(cmd)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def _part_device_path(disk_path: str, part_index: int) -> str:
    if disk_path[-1].isdigit():
        return f"{disk_path}p{part_index}"
    return f"{disk_path}{part_index}"


def parse_ntfsresize_min_bytes(stdout: str) -> Optional[int]:
    """Parse 'You might resize at <N> bytes' from `ntfsresize --info` output."""
    m = re.search(r"You might resize at\s+(\d+)\s+bytes", stdout or "")
    if m:
        return int(m.group(1))
    return None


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


def _detect_partition_fstype(pdev: str, known_fs: str = "") -> str:
    fs = (known_fs or "").strip()
    if fs:
        return fs
    try:
        return _run_cmd(["blkid", "-s", "TYPE", "-o", "value", pdev]).strip()
    except Exception:
        return ""


class LinuxDiskBackend(DiskBackend):
    """Cross-arch Linux backend (x86_64, aarch64, loongarch64, mips64el)."""

    def is_elevated(self) -> bool:
        return hasattr(os, "geteuid") and os.geteuid() == 0

    def _query_lsblk(self) -> dict:
        out = _run_cmd(
            [
                "lsblk",
                "--json",
                "-b",
                "-o",
                "NAME,PATH,TYPE,TRAN,RM,RO,SIZE,MODEL,SERIAL,MOUNTPOINT,MOUNTPOINTS,PARTTYPE,PARTLABEL,FSTYPE,LABEL,UUID,START",
            ]
        )
        return json.loads(out)

    def list_usb_disks(self) -> List[DiskInfo]:
        data = self._query_lsblk()
        swaps_text = ""
        swaps_path = Path("/proc/swaps")
        if swaps_path.exists():
            swaps_text = swaps_path.read_text(encoding="utf-8", errors="ignore")
        return parse_lsblk_usb_disks(data, swaps_text=swaps_text)

    def get_disk_info(self, disk_id: str) -> DiskInfo:
        for d in self.list_usb_disks():
            if d.disk_id == disk_id:
                return d
        raise DiskOperationError(f"未找到安全的 USB 目标盘: {disk_id}")

    def list_local_backup_volumes(self) -> List[LocalVolumeInfo]:
        data = self._query_lsblk()
        df_data: Dict[str, Tuple[int, int]] = {}
        for dev in data.get("blockdevices") or []:
            for node in [dev] + list(dev.get("children") or []):
                mp = node.get("mountpoint")
                if mp and mp != "[SWAP]":
                    try:
                        usage = shutil.disk_usage(str(mp))
                        df_data[str(mp)] = (usage.total, usage.free)
                    except OSError:
                        pass
        return parse_lsblk_backup_volumes(data, df_data)

    def read_partition_header(
        self, disk_id: str, partition: PartitionInfo, num_bytes: int = 4096
    ) -> bytes:
        disk = self.get_disk_info(disk_id)
        pdev = _part_device_path(disk.device_path, partition.index)
        try:
            with open(pdev, "rb") as fp:
                return fp.read(num_bytes)
        except OSError:
            return b""

    def _unmount_all_partitions(self, disk: DiskInfo) -> None:
        for p in disk.partitions:
            if p.mountpoint:
                subprocess.run(["umount", p.mountpoint], capture_output=True)

    def install_ventoy_gpt(
        self,
        disk_id: str,
        reserve_mb: int,
        bundle: VentoyBundle,
        progress_cb: Optional[Callable[[float, str], None]] = None,
    ) -> None:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        self._unmount_all_partitions(disk)
        machine = platform.machine().lower()

        if progress_cb:
            progress_cb(0.1, f"正在安装 Ventoy GPT ({machine})")

        if "loongarch" in machine or not bundle.has_linux_script:
            def fmt_p1(_spec) -> None:
                subprocess.run(["partprobe", disk.device_path], capture_output=True)
                subprocess.run(["udevadm", "settle"], capture_output=True)
                p1_dev = _part_device_path(disk.device_path, 1)
                if shutil.which("mkfs.ntfs"):
                    _run_cmd(["mkfs.ntfs", "-Q", "-c", "4096", "-L", "Ventoy", p1_dev])
                elif shutil.which("mkfs.exfat"):
                    _run_cmd(["mkfs.exfat", "-L", "Ventoy", p1_dev])
                else:
                    _run_cmd(["mkfs.vfat", "-F", "32", "-n", "VENTOY", p1_dev])

            install_ventoy_gpt_native(
                Path(disk.device_path),
                disk.size_bytes,
                reserve_mb=int(max(0, reserve_mb)),
                bundle=bundle,
                format_part1_cb=fmt_p1,
            )
        else:
            cmd = [
                "sh",
                str(bundle.root_dir / "Ventoy2Disk.sh"),
                "-I",
                "-g",
                "-r",
                str(int(max(0, reserve_mb))),
                disk.device_path,
            ]
            proc = subprocess.run(
                cmd,
                input="y\ny\n",
                cwd=str(bundle.root_dir),
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode != 0:
                raise DiskOperationError(f"Ventoy2Disk.sh 失败: {proc.stderr.strip() or proc.stdout.strip()}")
            subprocess.run(["udevadm", "settle"], capture_output=True)
            if shutil.which("mkfs.ntfs"):
                p1_dev = _part_device_path(disk.device_path, 1)
                subprocess.run(["umount", p1_dev], capture_output=True)
                _run_cmd(["mkfs.ntfs", "-Q", "-c", "4096", "-L", "Ventoy", p1_dev])
                subprocess.run(["udevadm", "settle"], capture_output=True)
        if progress_cb:
            progress_cb(1.0, "Ventoy GPT 安装完成")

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
        try:
            with self.open_partition_raw_reader(disk_id, 2) as raw_fp:
                reader = StreamFatReader(raw_fp)
                names = {name.upper() for name, is_dir, _c, _s in reader.list_dir("EFI/BOOT") if not is_dir}
                if names:
                    return ("BOOTAA64.EFI.DISABLED" in names) and ("BOOTAA64.EFI" not in names)
        except Exception:
            pass
        mp = self.mount_partition(disk_id, 2)
        try:
            efi_dir = mp / "EFI" / "BOOT"
            return (efi_dir / "BOOTAA64.EFI.disabled").exists() and not (
                efi_dir / "BOOTAA64.EFI"
            ).exists()
        finally:
            self.unmount_partition(disk_id, 2, mp)

    def create_gpt_partition(
        self,
        disk_id: str,
        size_bytes: int,
        type_guid: str,
        name: str,
        start_lba: Optional[int] = None,
    ) -> PartitionInfo:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        if start_lba is not None:
            total_sectors = disk.size_bytes // SECTOR_SIZE
            align_bytes = ALIGN_1MIB_SECTORS * SECTOR_SIZE
            aligned_size = max(align_bytes, ((size_bytes + align_bytes - 1) // align_bytes) * align_bytes)
            sectors = aligned_size // SECTOR_SIZE
            if start_lba % ALIGN_1MIB_SECTORS != 0:
                raise DiskOperationError(f"分区起始扇区未按 1 MiB 对齐: {start_lba}")
            end_lba = start_lba + sectors - 1
            with open(disk.device_path, "r+b") as fp:
                layout = read_gpt_layout(fp, total_sectors)
                if start_lba < layout.first_usable_lba or end_lba > layout.last_usable_lba:
                    raise DiskOperationError(f"分区超出可用 GPT 范围，无法创建 {name}")
                for existing in layout.slots.values():
                    if not (end_lba < existing.start_lba or start_lba > existing.end_lba):
                        raise DiskOperationError(f"目标区间与已有分区 {existing.name} 重叠，无法创建 {name}")
                slot_idx = 3
                while slot_idx in layout.slots:
                    slot_idx += 1
                if slot_idx > GPT_ENTRY_COUNT:
                    raise DiskOperationError("GPT 分区表槽位已满（最多 128 个）")
                layout.slots[slot_idx] = GptPartitionSpec(
                    name=name[:36],
                    type_guid=type_guid.upper(),
                    start_lba=start_lba,
                    end_lba=end_lba,
                    attributes=0,
                )
                write_gpt_layout(fp, total_sectors, layout)
            subprocess.run(["partprobe", disk.device_path], capture_output=True)
            subprocess.run(["udevadm", "settle"], capture_output=True)
            return PartitionInfo(
                index=slot_idx,
                start_lba=start_lba,
                sector_count=sectors,
                size_bytes=sectors * SECTOR_SIZE,
                type_guid=type_guid.upper(),
                name=name[:36],
                fs_type="RAW",
                label="",
                mountpoint=None,
            )

        next_idx = max([p.index for p in disk.partitions], default=0) + 1
        last_end_bytes = max([(p.start_lba + p.sector_count) * 512 for p in disk.partitions], default=1048576)
        start_mib = (last_end_bytes + 1048576 - 1) // 1048576
        size_mib = max(1, (size_bytes + 1048576 - 1) // 1048576)
        end_mib = start_mib + size_mib
        has_sgdisk = shutil.which("sgdisk") is not None
        cmd = build_partition_create_cmd(
            disk.device_path, next_idx, start_mib, end_mib, type_guid, name, has_sgdisk=has_sgdisk
        )
        _run_cmd(cmd)
        if not has_sgdisk and type_guid.upper() == "C12A7328-F81F-11D2-BA4B-00A0C93EC93B":
            _run_cmd(["parted", "-s", disk.device_path, "set", str(next_idx), "esp", "on"])
        subprocess.run(["partprobe", disk.device_path], capture_output=True)
        subprocess.run(["udevadm", "settle"], capture_output=True)
        return PartitionInfo(
            index=next_idx,
            start_lba=start_mib * 2048,
            sector_count=size_mib * 2048,
            size_bytes=size_mib * 1048576,
            type_guid=type_guid.upper(),
            name=name[:36],
            fs_type="RAW",
            label="",
            mountpoint=None,
        )

    def delete_gpt_partition(self, disk_id: str, part_index: int) -> None:
        if part_index < 3:
            raise DiskOperationError(f"拒绝删除受保护的 Ventoy 核心分区 {part_index}")
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        part = next((p for p in disk.partitions if p.index == part_index), None)
        if part is not None and part.mountpoint:
            subprocess.run(["umount", part.mountpoint], capture_output=True)
        total_sectors = disk.size_bytes // SECTOR_SIZE
        with open(disk.device_path, "r+b") as fp:
            layout = read_gpt_layout(fp, total_sectors)
            if part_index not in layout.slots:
                raise DiskOperationError(f"未找到 GPT 分区槽位 {part_index}")
            del layout.slots[part_index]
            write_gpt_layout(fp, total_sectors, layout)
        subprocess.run(["partprobe", disk.device_path], capture_output=True)
        subprocess.run(["udevadm", "settle"], capture_output=True)

    def get_partition_shrink_min_bytes(self, disk_id: str, part_index: int) -> int:
        disk = self.get_disk_info(disk_id)
        part = next((p for p in disk.partitions if p.index == part_index), None)
        if part is None:
            raise DiskOperationError(f"未找到分区 {part_index}")
        if part.fs_type.lower() != "ntfs":
            raise DiskOperationError(f"仅支持无损压缩 NTFS 分区（当前为 {part.fs_type or '未知'}）")
        if part.mountpoint:
            used = shutil.disk_usage(part.mountpoint).used
            est_min = _align_up_1mib_bytes(int(used * 1.08) + 128 * 1024 * 1024)
            return min(part.size_bytes, est_min)
        if not shutil.which("ntfsresize"):
            raise DiskOperationError("系统缺少 ntfsresize，请安装 ntfs-3g")
        pdev = _part_device_path(disk.device_path, part_index)
        out = _run_cmd(["ntfsresize", "--info", "--force", pdev], timeout=180)
        parsed = parse_ntfsresize_min_bytes(out)
        if parsed is None:
            raise DiskOperationError("无法从 ntfsresize --info 输出解析最小可压缩容量")
        return min(part.size_bytes, _align_up_1mib_bytes(parsed + 64 * 1024 * 1024))

    def _relocate_vtoyefi_linux(
        self,
        disk: DiskInfo,
        old_p2_start_lba: int,
        old_p2_end_lba: int,
        new_p2_start_lba: int,
        vtoyefi_blob: bytes,
    ) -> None:
        total_sectors = disk.size_bytes // SECTOR_SIZE
        p2_sectors = len(vtoyefi_blob) // SECTOR_SIZE
        new_p2_end_lba = new_p2_start_lba + p2_sectors - 1
        non_overlapping = (new_p2_end_lba < old_p2_start_lba) or (new_p2_start_lba > old_p2_end_lba)
        with open(disk.device_path, "r+b") as fp:
            layout = read_gpt_layout(fp, total_sectors)
            if 1 not in layout.slots or 2 not in layout.slots:
                raise DiskOperationError("GPT 分区表缺少 Ventoy 分区 1 或分区 2")
            layout.slots[1].end_lba = new_p2_start_lba - 1
            layout.slots[2].start_lba = new_p2_start_lba
            layout.slots[2].end_lba = new_p2_end_lba
            if non_overlapping:
                fp.seek(new_p2_start_lba * SECTOR_SIZE)
                fp.write(vtoyefi_blob)
                fp.flush()
                os.fsync(fp.fileno())
                write_gpt_layout(fp, total_sectors, layout)
                fp.seek(old_p2_start_lba * SECTOR_SIZE)
                fp.write(b"\x00" * 65536)
                fp.flush()
                os.fsync(fp.fileno())
            else:
                write_gpt_layout(fp, total_sectors, layout)
                fp.seek(new_p2_start_lba * SECTOR_SIZE)
                fp.write(vtoyefi_blob)
                fp.flush()
                os.fsync(fp.fileno())

    def shrink_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, shrink_bytes: int
    ) -> Tuple[PartitionInfo, PartitionInfo]:
        if not shutil.which("ntfsresize"):
            raise DiskOperationError("系统缺少 ntfsresize，请安装 ntfs-3g")
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        mib = 1024 * 1024
        if shrink_bytes <= 0 or shrink_bytes % mib != 0:
            raise DiskOperationError("压缩大小必须为正的 1 MiB 整数倍")
        parts = {p.index: p for p in disk.partitions}
        if 1 not in parts or 2 not in parts:
            raise DiskOperationError("目标盘不是有效的 Ventoy GPT 启动盘")
        p1, p2 = parts[1], parts[2]
        if p1.fs_type.lower() != "ntfs":
            raise DiskOperationError(f"仅支持无损压缩 NTFS 主区（当前为 {p1.fs_type or '未知'}）")
        if not _is_vtoyefi_part(p2) or p2.start_lba != p1.start_lba + p1.sector_count:
            raise DiskOperationError("VTOYEFI 与 Ventoy 主区不相邻，无法安全无损压缩")

        new_p1_bytes = p1.size_bytes - shrink_bytes
        if new_p1_bytes < 256 * mib:
            raise DiskOperationError("压缩后主区容量不能小于 256 MiB")

        self._unmount_all_partitions(disk)
        p1_dev = _part_device_path(disk.device_path, 1)
        p2_dev = _part_device_path(disk.device_path, 2)

        info_out = _run_cmd(["ntfsresize", "--info", "--force", p1_dev], timeout=180)
        actual_min = parse_ntfsresize_min_bytes(info_out)
        if actual_min is None:
            raise DiskOperationError("无法从 ntfsresize --info 解析最小容量")
        if new_p1_bytes < actual_min + 16 * mib:
            raise DiskOperationError(
                f"压缩目标 {new_p1_bytes // mib} MiB 低于 NTFS 最小安全边界 {(actual_min + 16 * mib) // mib} MiB"
            )

        _run_cmd(["ntfsresize", "--no-action", "--force", "--size", str(new_p1_bytes), p1_dev], timeout=300)

        with open(p2_dev, "rb") as fp2:
            vtoyefi_blob = fp2.read(p2.size_bytes)
        if len(vtoyefi_blob) != p2.size_bytes or vtoyefi_blob[510:512] != b"\x55\xAA":
            raise DiskOperationError("读取 VTOYEFI 镜像校验失败，已中止压缩以保护引导区")

        proc = subprocess.run(
            ["ntfsresize", "--force", "--size", str(new_p1_bytes), p1_dev],
            input="y\n",
            capture_output=True,
            text=True,
            timeout=600,
        )
        if proc.returncode != 0:
            raise DiskOperationError(f"ntfsresize 压缩失败: {proc.stderr.strip() or proc.stdout.strip()}")

        old_p2_start = p2.start_lba
        old_p2_end = p2.start_lba + p2.sector_count - 1
        new_p2_start = p1.start_lba + (new_p1_bytes // SECTOR_SIZE)
        self._relocate_vtoyefi_linux(disk, old_p2_start, old_p2_end, new_p2_start, vtoyefi_blob)
        subprocess.run(["partprobe", disk.device_path], capture_output=True)
        subprocess.run(["udevadm", "settle"], capture_output=True)
        _run_cmd(["ntfsresize", "--info", "--force", p1_dev], timeout=180)
        updated = self.get_disk_info(disk_id)
        up = {p.index: p for p in updated.partitions}
        return up[1], up[2]

    def expand_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, target_p2_end_lba: int
    ) -> Tuple[PartitionInfo, PartitionInfo]:
        if not shutil.which("ntfsresize"):
            raise DiskOperationError("系统缺少 ntfsresize，请安装 ntfs-3g")
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        parts = {p.index: p for p in disk.partitions}
        if 1 not in parts or 2 not in parts:
            raise DiskOperationError("目标盘不是有效的 Ventoy GPT 启动盘")
        p1, p2 = parts[1], parts[2]
        if p1.fs_type.lower() != "ntfs":
            raise DiskOperationError(f"仅支持无损扩容 NTFS 主区（当前为 {p1.fs_type or '未知'}）")
        old_p2_start = p2.start_lba
        old_p2_end = p2.start_lba + p2.sector_count - 1
        if not _is_vtoyefi_part(p2) or old_p2_start != p1.start_lba + p1.sector_count:
            raise DiskOperationError("VTOYEFI 与 Ventoy 主区不相邻，无法安全扩容")
        if target_p2_end_lba <= old_p2_end:
            raise DiskOperationError("目标 VTOYEFI 结束位置必须大于当前位置")
        total_sectors = disk.size_bytes // SECTOR_SIZE
        usable_end = total_sectors - GPT_RESERVED_SECTORS - 1
        new_p2_start = target_p2_end_lba - p2.sector_count + 1
        if target_p2_end_lba > usable_end:
            raise DiskOperationError("目标位置超出磁盘 GPT 可用末尾")
        for other in disk.partitions:
            if other.index >= 3:
                o_end = other.start_lba + other.sector_count - 1
                if not (target_p2_end_lba < other.start_lba or new_p2_start > o_end):
                    raise DiskOperationError(f"扩容区间与分区 {other.name} 重叠")

        self._unmount_all_partitions(disk)
        p1_dev = _part_device_path(disk.device_path, 1)
        p2_dev = _part_device_path(disk.device_path, 2)
        with open(p2_dev, "rb") as fp2:
            vtoyefi_blob = fp2.read(p2.size_bytes)
        if len(vtoyefi_blob) != p2.size_bytes or vtoyefi_blob[510:512] != b"\x55\xAA":
            raise DiskOperationError("读取 VTOYEFI 镜像校验失败，已中止扩容以保护引导区")

        self._relocate_vtoyefi_linux(disk, old_p2_start, old_p2_end, new_p2_start, vtoyefi_blob)
        subprocess.run(["partprobe", disk.device_path], capture_output=True)
        subprocess.run(["udevadm", "settle"], capture_output=True)
        proc = subprocess.run(
            ["ntfsresize", "--force", p1_dev],
            input="y\n",
            capture_output=True,
            text=True,
            timeout=600,
        )
        if proc.returncode != 0:
            raise DiskOperationError(f"ntfsresize 扩容失败: {proc.stderr.strip() or proc.stdout.strip()}")
        subprocess.run(["udevadm", "settle"], capture_output=True)
        updated = self.get_disk_info(disk_id)
        up = {p.index: p for p in updated.partitions}
        return up[1], up[2]

    def set_gpt_partition_type(
        self, disk_id: str, part_index: int, type_guid: str, name: Optional[str] = None
    ) -> None:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        if shutil.which("sgdisk"):
            cmd = ["sgdisk", "-t", f"{part_index}:{type_guid}"]
            if name is not None:
                cmd.extend(["-c", f"{part_index}:{name[:36]}"])
            cmd.append(disk.device_path)
            _run_cmd(cmd)
        elif type_guid.upper() == "C12A7328-F81F-11D2-BA4B-00A0C93EC93B":
            _run_cmd(["parted", "-s", disk.device_path, "set", str(part_index), "esp", "on"])
        else:
            _run_cmd(["parted", "-s", disk.device_path, "set", str(part_index), "esp", "off"])
        subprocess.run(["udevadm", "settle"], capture_output=True)

    def format_fat32(self, disk_id: str, part_index: int, volume_label: str) -> Optional[str]:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        pdev = _part_device_path(disk.device_path, part_index)
        safe_lbl = (volume_label or "LINEBOOT")[:11]
        _run_cmd(["mkfs.vfat", "-F", "32", "-n", safe_lbl, pdev])
        try:
            return _run_cmd(["blkid", "-s", "UUID", "-o", "value", pdev]).strip() or None
        except DiskOperationError:
            return None

    def mount_partition(self, disk_id: str, part_index: int) -> Path:
        disk = self.get_disk_info(disk_id)
        known_fs = ""
        for p in disk.partitions:
            if p.index == part_index:
                if p.mountpoint:
                    return Path(p.mountpoint)
                known_fs = p.fs_type or ""
        pdev = _part_device_path(disk.device_path, part_index)
        fs_low = _detect_partition_fstype(pdev, known_fs).lower()
        mnt = Path(tempfile.mkdtemp(prefix=f"lineboot_mnt_{disk_id}_p{part_index}_"))
        try:
            if fs_low == "vfat" or fs_low.startswith("fat"):
                try:
                    _run_cmd(["mount", "-t", "vfat", "-o", "rw,utf8,shortname=mixed", pdev, str(mnt)])
                except DiskOperationError:
                    _run_cmd(["mount", pdev, str(mnt)])
            else:
                _run_cmd(["mount", pdev, str(mnt)])
        except Exception:
            shutil.rmtree(str(mnt), ignore_errors=True)
            raise
        return mnt

    def unmount_partition(
        self, disk_id: str, part_index: int, mount_path: Optional[Path] = None
    ) -> None:
        if mount_path is None:
            return
        subprocess.run(["sync"], capture_output=True)
        subprocess.run(["umount", str(mount_path)], capture_output=True)
        if str(mount_path).startswith(tempfile.gettempdir()):
            try:
                mount_path.rmdir()
            except OSError:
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
        pdev = _part_device_path(disk.device_path, part_index)
        src = Path(src_path)
        total = src.stat().st_size
        done = 0
        buf = bytearray(_CHUNK_SIZE)
        mv = memoryview(buf)
        last_emit = 0.0
        with src.open("rb") as f_in, open(pdev, "wb") as f_out:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("写入已取消")
                n = f_in.readinto(mv)
                if not n:
                    break
                f_out.write(mv[:n])
                done += n
                if progress_cb:
                    now = time.monotonic()
                    if (now - last_emit) >= 0.05 or done >= total:
                        progress_cb(done, total)
                        last_emit = now
            f_out.flush()
            os.fsync(f_out.fileno())
        return done

    @contextmanager
    def open_partition_raw_reader(self, disk_id: str, part_index: int):
        disk = self.get_disk_info(disk_id)
        pdev = _part_device_path(disk.device_path, part_index)
        with open(pdev, "rb") as fp:
            yield fp

    @contextmanager
    def open_partition_raw_writer(self, disk_id: str, part_index: int):
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        pdev = _part_device_path(disk.device_path, part_index)
        with open(pdev, "wb") as fp:
            yield fp
            fp.flush()
            os.fsync(fp.fileno())

    def flush_disk(self, disk_id: str) -> None:
        _ = self.get_disk_info(disk_id)
        subprocess.run(["sync"], capture_output=True)
