from __future__ import annotations

import hashlib
import lzma
import shutil
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from lineboot.core.fat_reader import extract_fat_image
from lineboot.core.iso_inspector import GPT_TYPE_BASIC_DATA, GPT_TYPE_ESP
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
)
from lineboot.core.ventoy_provider import VentoyBundle

_CHUNK_SIZE = 4 * 1024 * 1024


@dataclass
class _MockPartitionState:
    index: int
    start_lba: int
    sector_count: int
    type_guid: str
    name: str
    fs_type: str
    label: str
    mount_dir: Path
    raw_file: Optional[Path] = None
    uuid: Optional[str] = None
    header_bytes: bytes = b""
    is_mounted: bool = True

    @property
    def size_bytes(self) -> int:
        return self.sector_count * SECTOR_SIZE

    def to_info(self) -> PartitionInfo:
        return PartitionInfo(
            index=self.index,
            start_lba=self.start_lba,
            sector_count=self.sector_count,
            size_bytes=self.size_bytes,
            type_guid=self.type_guid,
            name=self.name,
            fs_type=self.fs_type,
            label=self.label,
            mountpoint=str(self.mount_dir) if self.is_mounted else None,
            uuid=self.uuid,
        )


@dataclass
class _MockDiskState:
    disk_id: str
    device_path: str
    model: str
    serial: str
    size_bytes: int
    bus_type: str
    is_removable_usb: bool
    is_system: bool
    is_boot: bool
    root_dir: Path
    partitions: List[_MockPartitionState] = field(default_factory=list)
    vtoyefi_arm64_disabled: bool = False
    unmovable_floor_bytes: int = 0

    def to_info(self) -> DiskInfo:
        return DiskInfo(
            disk_id=self.disk_id,
            device_path=self.device_path,
            model=self.model,
            serial=self.serial,
            size_bytes=self.size_bytes,
            bus_type=self.bus_type,
            is_removable_usb=self.is_removable_usb,
            is_system=self.is_system,
            is_boot=self.is_boot,
            partitions=[p.to_info() for p in self.partitions],
        )


class MockDiskBackend(DiskBackend):
    """Virtual disk backend backed by temp directories and raw slice files (zero physical disk I/O)."""

    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = Path(workspace_dir)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self._disks: Dict[str, _MockDiskState] = {}
        self._local_volumes: List[LocalVolumeInfo] = []
        self._lock = threading.RLock()

    def add_virtual_usb(
        self,
        disk_id: str,
        model: str,
        size_bytes: int,
        serial: Optional[str] = None,
        initial_files: Optional[Dict[str, bytes]] = None,
        unreadable_header: Optional[bytes] = None,
        part_label: str = "USB_DATA",
        is_removable_usb: bool = True,
        is_system: bool = False,
        is_boot: bool = False,
        bus_type: str = "USB",
    ) -> DiskInfo:
        with self._lock:
            d_root = self.workspace_dir / f"disk_{disk_id}"
            if d_root.exists():
                shutil.rmtree(d_root)
            d_root.mkdir(parents=True, exist_ok=True)
            state = _MockDiskState(
                disk_id=disk_id,
                device_path=f"/mock/{disk_id}",
                model=model,
                serial=serial or f"MOCK-{disk_id.upper()}",
                size_bytes=size_bytes,
                bus_type=bus_type,
                is_removable_usb=is_removable_usb,
                is_system=is_system,
                is_boot=is_boot,
                root_dir=d_root,
            )
            if initial_files is not None:
                p_dir = d_root / "part1"
                p_dir.mkdir(parents=True, exist_ok=True)
                for rel, data in initial_files.items():
                    target = p_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                sec_cnt = max(2048, (size_bytes // SECTOR_SIZE) - 4096)
                state.partitions.append(
                    _MockPartitionState(
                        index=1,
                        start_lba=2048,
                        sector_count=sec_cnt,
                        type_guid=GPT_TYPE_BASIC_DATA,
                        name=part_label,
                        fs_type="exFAT",
                        label=part_label,
                        mount_dir=p_dir,
                        is_mounted=True,
                    )
                )
            elif unreadable_header is not None:
                p_dir = d_root / "part1_raw"
                p_dir.mkdir(parents=True, exist_ok=True)
                sec_cnt = max(2048, (size_bytes // SECTOR_SIZE) - 4096)
                state.partitions.append(
                    _MockPartitionState(
                        index=1,
                        start_lba=2048,
                        sector_count=sec_cnt,
                        type_guid=GPT_TYPE_BASIC_DATA,
                        name="EXT4DATA",
                        fs_type="",
                        label="",
                        mount_dir=p_dir,
                        header_bytes=unreadable_header,
                        is_mounted=False,
                    )
                )
            self._disks[disk_id] = state
            return state.to_info()

    def add_local_volume(
        self,
        mountpoint: Path,
        disk_id: str,
        label: str,
        total_bytes: int,
        free_bytes: int,
        is_system_drive: bool = False,
        is_fixed: bool = True,
        is_readonly: bool = False,
    ) -> LocalVolumeInfo:
        mp = Path(mountpoint)
        mp.mkdir(parents=True, exist_ok=True)
        vol = LocalVolumeInfo(
            mountpoint=mp,
            disk_id=disk_id,
            label=label,
            total_bytes=total_bytes,
            free_bytes=free_bytes,
            is_system_drive=is_system_drive,
            is_fixed=is_fixed,
            is_readonly=is_readonly,
        )
        self._local_volumes.append(vol)
        return vol

    def set_mock_ntfs_min_floor(self, disk_id: str, floor_bytes: int) -> None:
        with self._lock:
            state = self._get_state(disk_id)
            state.unmovable_floor_bytes = max(0, int(floor_bytes))

    def set_mock_part_fs(self, disk_id: str, part_index: int, fs_type: str) -> None:
        with self._lock:
            state = self._get_state(disk_id)
            p = self._get_part(state, part_index)
            p.fs_type = fs_type

    def _get_state(self, disk_id: str) -> _MockDiskState:
        if disk_id not in self._disks:
            raise DiskOperationError(f"Unknown mock disk: {disk_id}")
        return self._disks[disk_id]

    def _get_part(self, state: _MockDiskState, part_index: int) -> _MockPartitionState:
        for p in state.partitions:
            if p.index == part_index:
                return p
        raise DiskOperationError(f"Partition {part_index} not found on disk {state.disk_id}")

    def is_elevated(self) -> bool:
        return True

    def list_usb_disks(self) -> List[DiskInfo]:
        with self._lock:
            return [
                s.to_info()
                for s in self._disks.values()
                if s.is_removable_usb and not s.is_system and not s.is_boot
            ]

    def get_disk_info(self, disk_id: str) -> DiskInfo:
        with self._lock:
            return self._get_state(disk_id).to_info()

    def list_local_backup_volumes(self) -> List[LocalVolumeInfo]:
        return list(self._local_volumes)

    def read_partition_header(
        self, disk_id: str, partition: PartitionInfo, num_bytes: int = 4096
    ) -> bytes:
        with self._lock:
            state = self._get_state(disk_id)
            p = self._get_part(state, partition.index)
            if p.header_bytes:
                return p.header_bytes[:num_bytes]
            if p.raw_file and p.raw_file.exists():
                with p.raw_file.open("rb") as fp:
                    return fp.read(num_bytes)
            return b"\x00" * num_bytes

    def install_ventoy_gpt(
        self,
        disk_id: str,
        reserve_mb: int,
        bundle: VentoyBundle,
        progress_cb: Optional[Callable[[float, str], None]] = None,
    ) -> None:
        with self._lock:
            state = self._get_state(disk_id)
            assert_safe_target_disk(state.to_info())
            if progress_cb:
                progress_cb(0.1, "正在初始化 GPT 分区表")

            total_sectors = state.size_bytes // SECTOR_SIZE
            reserve_sectors = (max(0, int(reserve_mb)) * 1024 * 1024) // SECTOR_SIZE
            usable_end = total_sectors - GPT_RESERVED_SECTORS - 1
            part2_end_raw = usable_end - reserve_sectors
            part2_end = (part2_end_raw // ALIGN_1MIB_SECTORS) * ALIGN_1MIB_SECTORS - 1
            if reserve_sectors == 0 and (part2_end_raw + 1) % ALIGN_1MIB_SECTORS == 0:
                part2_end = part2_end_raw
            part2_start = part2_end - VTOYEFI_SECTORS + 1
            part1_start = ALIGN_1MIB_SECTORS
            part1_end = part2_start - 1
            if part1_end <= part1_start + 2048:
                raise DiskOperationError("虚拟磁盘容量不足以容纳 Ventoy 主区与保留空间")

            # Reset mock disk directory
            for child in list(state.root_dir.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            state.partitions.clear()
            state.vtoyefi_arm64_disabled = False
            state.unmovable_floor_bytes = 0

            p1_dir = state.root_dir / "part1_ventoy"
            p2_dir = state.root_dir / "part2_vtoyefi"
            p1_dir.mkdir(parents=True, exist_ok=True)
            p2_dir.mkdir(parents=True, exist_ok=True)

            # Seed VTOYEFI contents from bundle if available, else realistic placeholder EFI files
            if bundle.disk_img_xz and bundle.disk_img_xz.exists():
                try:
                    raw_vtoy = lzma.decompress(bundle.disk_img_xz.read_bytes())
                    extract_fat_image(raw_vtoy, p2_dir)
                except Exception:
                    pass
            if not (p2_dir / "EFI" / "BOOT" / "BOOTAA64.EFI").exists():
                efi_boot = p2_dir / "EFI" / "BOOT"
                efi_boot.mkdir(parents=True, exist_ok=True)
                (efi_boot / "BOOTX64.EFI").write_bytes(b"MZ-VENTOY-X64")
                (efi_boot / "BOOTAA64.EFI").write_bytes(b"MZ-VENTOY-ARM64")

            state.partitions.append(
                _MockPartitionState(
                    index=1,
                    start_lba=part1_start,
                    sector_count=part1_end - part1_start + 1,
                    type_guid=GPT_TYPE_BASIC_DATA,
                    name="Ventoy",
                    fs_type="NTFS",
                    label="Ventoy",
                    mount_dir=p1_dir,
                    uuid="VENT-0001",
                    is_mounted=True,
                )
            )
            state.partitions.append(
                _MockPartitionState(
                    index=2,
                    start_lba=part2_start,
                    sector_count=part2_end - part2_start + 1,
                    type_guid=GPT_TYPE_ESP,
                    name="VTOYEFI",
                    fs_type="FAT16",
                    label="VTOYEFI",
                    mount_dir=p2_dir,
                    uuid="VTOY-EF10",
                    is_mounted=True,
                )
            )
            if progress_cb:
                progress_cb(1.0, "Ventoy GPT 安装完成")

    def toggle_vtoyefi_arm64(self, disk_id: str, disable: bool) -> bool:
        with self._lock:
            state = self._get_state(disk_id)
            assert_safe_target_disk(state.to_info())
            p2 = self._get_part(state, 2)
            efi_dir = p2.mount_dir / "EFI" / "BOOT"
            active = efi_dir / "BOOTAA64.EFI"
            disabled = efi_dir / "BOOTAA64.EFI.disabled"
            if disable:
                if active.exists():
                    if disabled.exists():
                        disabled.unlink()
                    active.rename(disabled)
                state.vtoyefi_arm64_disabled = True
                return True
            if disabled.exists():
                if active.exists():
                    active.unlink()
                disabled.rename(active)
            state.vtoyefi_arm64_disabled = False
            return True

    def get_vtoyefi_arm64_disabled(self, disk_id: str) -> bool:
        with self._lock:
            state = self._get_state(disk_id)
            try:
                p2 = self._get_part(state, 2)
            except DiskOperationError:
                return False
            efi_dir = p2.mount_dir / "EFI" / "BOOT"
            return (efi_dir / "BOOTAA64.EFI.disabled").exists() and not (
                efi_dir / "BOOTAA64.EFI"
            ).exists()

    def create_gpt_partition(
        self,
        disk_id: str,
        size_bytes: int,
        type_guid: str,
        name: str,
        start_lba: Optional[int] = None,
    ) -> PartitionInfo:
        with self._lock:
            state = self._get_state(disk_id)
            assert_safe_target_disk(state.to_info())
            align_bytes = ALIGN_1MIB_SECTORS * SECTOR_SIZE
            aligned_size = max(align_bytes, ((size_bytes + align_bytes - 1) // align_bytes) * align_bytes)
            sectors = aligned_size // SECTOR_SIZE
            total_sectors = state.size_bytes // SECTOR_SIZE
            if start_lba is not None:
                if start_lba % ALIGN_1MIB_SECTORS != 0:
                    raise DiskOperationError(f"分区起始扇区未按 1 MiB 对齐: {start_lba}")
                end_lba = start_lba + sectors - 1
                if start_lba < ALIGN_1MIB_SECTORS or end_lba > total_sectors - GPT_RESERVED_SECTORS - 1:
                    raise DiskOperationError(f"磁盘 {disk_id} 指定区间超出可用 GPT 范围，无法创建 {name}")
                for existing in state.partitions:
                    ex_end = existing.start_lba + existing.sector_count - 1
                    if not (end_lba < existing.start_lba or start_lba > ex_end):
                        raise DiskOperationError(
                            f"磁盘 {disk_id} 指定区间与分区 {existing.name} 重叠，无法创建 {name}"
                        )
                used = {p.index for p in state.partitions}
                next_idx = 3
                while next_idx in used:
                    next_idx += 1
            else:
                next_idx = max([p.index for p in state.partitions], default=0) + 1
                last_end = max([p.start_lba + p.sector_count - 1 for p in state.partitions], default=ALIGN_1MIB_SECTORS - 1)
                start_lba = ((last_end + 1 + ALIGN_1MIB_SECTORS - 1) // ALIGN_1MIB_SECTORS) * ALIGN_1MIB_SECTORS
                if start_lba + sectors > total_sectors - GPT_RESERVED_SECTORS:
                    raise DiskOperationError(f"磁盘 {disk_id} 末尾保留空间不足，无法创建分区 {name}")

            p_dir = state.root_dir / f"part{next_idx}"
            if p_dir.exists():
                shutil.rmtree(p_dir)
            p_dir.mkdir(parents=True, exist_ok=True)
            raw_file = state.root_dir / f"part{next_idx}.raw"
            if raw_file.exists():
                raw_file.unlink()
            ps = _MockPartitionState(
                index=next_idx,
                start_lba=start_lba,
                sector_count=sectors,
                type_guid=type_guid,
                name=name[:36],
                fs_type="RAW",
                label=name[:11],
                mount_dir=p_dir,
                raw_file=raw_file,
                is_mounted=False,
            )
            state.partitions.append(ps)
            return ps.to_info()

    def delete_gpt_partition(self, disk_id: str, part_index: int) -> None:
        if part_index < 3:
            raise DiskOperationError(f"拒绝删除受保护的 Ventoy 核心分区 {part_index}")
        with self._lock:
            state = self._get_state(disk_id)
            assert_safe_target_disk(state.to_info())
            p = self._get_part(state, part_index)
            state.partitions = [x for x in state.partitions if x.index != part_index]
            if p.mount_dir.exists():
                shutil.rmtree(p.mount_dir, ignore_errors=True)
            if p.raw_file is not None and p.raw_file.exists():
                try:
                    p.raw_file.unlink()
                except OSError:
                    pass

    def get_partition_shrink_min_bytes(self, disk_id: str, part_index: int) -> int:
        with self._lock:
            state = self._get_state(disk_id)
            p = self._get_part(state, part_index)
            if p.fs_type.upper() != "NTFS":
                raise DiskOperationError(f"仅支持无损压缩 NTFS 分区（当前为 {p.fs_type or '未知'}）")
            used_bytes = 0
            if p.mount_dir.exists():
                for fp in p.mount_dir.rglob("*"):
                    if fp.is_file():
                        try:
                            used_bytes += fp.stat().st_size
                        except OSError:
                            pass
            mib = 1024 * 1024
            raw_min = max(used_bytes + 64 * mib, state.unmovable_floor_bytes)
            aligned_min = ((raw_min + mib - 1) // mib) * mib
            return min(p.size_bytes, aligned_min)

    def shrink_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, shrink_bytes: int
    ) -> Tuple[PartitionInfo, PartitionInfo]:
        with self._lock:
            state = self._get_state(disk_id)
            assert_safe_target_disk(state.to_info())
            mib = 1024 * 1024
            if shrink_bytes <= 0 or shrink_bytes % mib != 0:
                raise DiskOperationError("压缩大小必须为正的 1 MiB 整数倍")
            p1 = self._get_part(state, 1)
            p2 = self._get_part(state, 2)
            if p1.fs_type.upper() != "NTFS":
                raise DiskOperationError(f"仅支持无损压缩 NTFS 主区（当前为 {p1.fs_type or '未知'}）")
            if p2.start_lba != p1.start_lba + p1.sector_count:
                raise DiskOperationError("VTOYEFI 与 Ventoy 主区不相邻，无法安全无损压缩")
            min_bytes = self.get_partition_shrink_min_bytes(disk_id, 1)
            new_p1_bytes = p1.size_bytes - shrink_bytes
            if new_p1_bytes < max(min_bytes, 256 * mib):
                raise DiskOperationError(
                    f"压缩后主区 {new_p1_bytes // mib} MiB 小于安全下限 {max(min_bytes, 256 * mib) // mib} MiB"
                )
            p1.sector_count = new_p1_bytes // SECTOR_SIZE
            p2.start_lba = p1.start_lba + p1.sector_count
            return p1.to_info(), p2.to_info()

    def expand_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, target_p2_end_lba: int
    ) -> Tuple[PartitionInfo, PartitionInfo]:
        with self._lock:
            state = self._get_state(disk_id)
            assert_safe_target_disk(state.to_info())
            p1 = self._get_part(state, 1)
            p2 = self._get_part(state, 2)
            if p1.fs_type.upper() != "NTFS":
                raise DiskOperationError(f"仅支持无损扩容 NTFS 主区（当前为 {p1.fs_type or '未知'}）")
            old_p2_end = p2.start_lba + p2.sector_count - 1
            if p2.start_lba != p1.start_lba + p1.sector_count:
                raise DiskOperationError("VTOYEFI 与 Ventoy 主区不相邻，无法安全扩容")
            if target_p2_end_lba <= old_p2_end:
                raise DiskOperationError("目标 VTOYEFI 结束位置必须大于当前位置")
            total_sectors = state.size_bytes // SECTOR_SIZE
            usable_end = total_sectors - GPT_RESERVED_SECTORS - 1
            new_p2_start = target_p2_end_lba - p2.sector_count + 1
            if target_p2_end_lba > usable_end:
                raise DiskOperationError("目标位置超出磁盘 GPT 可用末尾")
            for other in state.partitions:
                if other.index >= 3:
                    o_end = other.start_lba + other.sector_count - 1
                    if not (target_p2_end_lba < other.start_lba or new_p2_start > o_end):
                        raise DiskOperationError(f"扩容区间与分区 {other.name} 重叠")
            p2.start_lba = new_p2_start
            p1.sector_count = new_p2_start - p1.start_lba
            return p1.to_info(), p2.to_info()

    def set_gpt_partition_type(
        self,
        disk_id: str,
        part_index: int,
        type_guid: str,
        name: Optional[str] = None,
    ) -> None:
        with self._lock:
            state = self._get_state(disk_id)
            assert_safe_target_disk(state.to_info())
            p = self._get_part(state, part_index)
            p.type_guid = type_guid
            if name is not None:
                p.name = name[:36]

    def format_fat32(self, disk_id: str, part_index: int, volume_label: str) -> Optional[str]:
        with self._lock:
            state = self._get_state(disk_id)
            assert_safe_target_disk(state.to_info())
            p = self._get_part(state, part_index)
            if p.mount_dir.exists():
                shutil.rmtree(p.mount_dir)
            p.mount_dir.mkdir(parents=True, exist_ok=True)
            p.fs_type = "FAT32"
            p.label = volume_label[:11]
            digest = hashlib.md5(f"{disk_id}-{part_index}-{uuid.uuid4()}".encode("utf-8")).hexdigest().upper()
            p.uuid = f"{digest[0:4]}-{digest[4:8]}"
            return p.uuid

    def mount_partition(self, disk_id: str, part_index: int) -> Path:
        with self._lock:
            state = self._get_state(disk_id)
            p = self._get_part(state, part_index)
            p.mount_dir.mkdir(parents=True, exist_ok=True)
            p.is_mounted = True
            return p.mount_dir

    def unmount_partition(
        self, disk_id: str, part_index: int, mount_path: Optional[Path] = None
    ) -> None:
        with self._lock:
            state = self._get_state(disk_id)
            p = self._get_part(state, part_index)
            # Keep Partition 1 (Ventoy) visible in mock mode only when user queries? No, preserve state flag cleanly.
            p.is_mounted = True if part_index == 1 else False

    def write_raw_partition(
        self,
        disk_id: str,
        part_index: int,
        src_path: Path,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_event=None,
    ) -> int:
        state = self._get_state(disk_id)
        assert_safe_target_disk(state.to_info())
        p = self._get_part(state, part_index)
        src = Path(src_path)
        total = src.stat().st_size
        if total > p.size_bytes:
            raise DiskOperationError(f"镜像大小 ({total}) 超过分区 {part_index} 容量 ({p.size_bytes})")
        if p.raw_file is None:
            p.raw_file = state.root_dir / f"part{part_index}.raw"
        done = 0
        with src.open("rb") as f_in, p.raw_file.open("wb") as f_out:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("写入已取消")
                chunk = f_in.read(_CHUNK_SIZE)
                if not chunk:
                    break
                f_out.write(chunk)
                done += len(chunk)
                if progress_cb is not None:
                    progress_cb(done, total)
        p.fs_type = "ISO9660/RAW"
        return done

    @contextmanager
    def open_partition_raw_reader(self, disk_id: str, part_index: int):
        state = self._get_state(disk_id)
        p = self._get_part(state, part_index)
        if p.raw_file is None or not p.raw_file.exists():
            # Create empty file backed reader if partition was formatted as FAT32 dir
            tmp_raw = state.root_dir / f"part{part_index}.raw"
            if not tmp_raw.exists():
                tmp_raw.write_bytes(b"")
            p.raw_file = tmp_raw
        with p.raw_file.open("rb") as fp:
            yield fp

    @contextmanager
    def open_partition_raw_writer(self, disk_id: str, part_index: int):
        state = self._get_state(disk_id)
        assert_safe_target_disk(state.to_info())
        p = self._get_part(state, part_index)
        if p.raw_file is None:
            p.raw_file = state.root_dir / f"part{part_index}.raw"
        with p.raw_file.open("wb") as fp:
            yield fp

    def flush_disk(self, disk_id: str) -> None:
        _ = self._get_state(disk_id)
