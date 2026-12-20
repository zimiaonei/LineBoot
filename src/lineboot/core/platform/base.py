from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

from lineboot.core.models import DiskInfo, LocalVolumeInfo, PartitionInfo
from lineboot.core.ventoy_provider import VentoyBundle


class UnsafeDiskError(RuntimeError):
    """Raised when an operation attempts to target a system, boot, fixed, or forbidden disk."""


class DiskOperationError(RuntimeError):
    """Raised when a low-level disk partitioning, formatting, mounting, or I/O step fails."""


def assert_safe_target_disk(
    disk: DiskInfo,
    forbidden_disk_ids: Optional[Set[str]] = None,
) -> None:
    if disk.is_system or disk.is_boot:
        raise UnsafeDiskError(f"拒绝操作：检测到系统盘或引导盘 ({disk.model} / {disk.device_path})")
    if not disk.is_removable_usb:
        raise UnsafeDiskError(
            f"拒绝操作：目标磁盘不是可移动 USB 设备 ({disk.model} / {disk.bus_type})"
        )
    if forbidden_disk_ids and disk.disk_id in forbidden_disk_ids:
        raise UnsafeDiskError(f"拒绝操作：该磁盘已被受保护列表锁定 ({disk.disk_id})")


class DiskBackend(ABC):
    @abstractmethod
    def is_elevated(self) -> bool: ...

    @abstractmethod
    def list_usb_disks(self) -> List[DiskInfo]: ...

    @abstractmethod
    def get_disk_info(self, disk_id: str) -> DiskInfo: ...

    @abstractmethod
    def list_local_backup_volumes(self) -> List[LocalVolumeInfo]: ...

    @abstractmethod
    def read_partition_header(
        self, disk_id: str, partition: PartitionInfo, num_bytes: int = 4096
    ) -> bytes: ...

    @abstractmethod
    def install_ventoy_gpt(
        self,
        disk_id: str,
        reserve_mb: int,
        bundle: VentoyBundle,
        progress_cb: Optional[Callable[[float, str], None]] = None,
    ) -> None: ...

    @abstractmethod
    def toggle_vtoyefi_arm64(self, disk_id: str, disable: bool) -> bool: ...

    @abstractmethod
    def get_vtoyefi_arm64_disabled(self, disk_id: str) -> bool: ...

    @abstractmethod
    def create_gpt_partition(
        self,
        disk_id: str,
        size_bytes: int,
        type_guid: str,
        name: str,
        start_lba: Optional[int] = None,
    ) -> PartitionInfo: ...

    @abstractmethod
    def delete_gpt_partition(self, disk_id: str, part_index: int) -> None: ...

    @abstractmethod
    def get_partition_shrink_min_bytes(self, disk_id: str, part_index: int) -> int: ...

    @abstractmethod
    def shrink_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, shrink_bytes: int
    ) -> Tuple[PartitionInfo, PartitionInfo]: ...

    @abstractmethod
    def expand_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, target_p2_end_lba: int
    ) -> Tuple[PartitionInfo, PartitionInfo]: ...

    @abstractmethod
    def set_gpt_partition_type(
        self,
        disk_id: str,
        part_index: int,
        type_guid: str,
        name: Optional[str] = None,
    ) -> None: ...

    @abstractmethod
    def format_fat32(
        self, disk_id: str, part_index: int, volume_label: str
    ) -> Optional[str]: ...

    @abstractmethod
    def mount_partition(self, disk_id: str, part_index: int) -> Path: ...

    @abstractmethod
    def unmount_partition(
        self, disk_id: str, part_index: int, mount_path: Optional[Path] = None
    ) -> None: ...

    @abstractmethod
    def write_raw_partition(
        self,
        disk_id: str,
        part_index: int,
        src_path: Path,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_event=None,
    ) -> int: ...

    @abstractmethod
    def open_partition_raw_reader(self, disk_id: str, part_index: int): ...

    @abstractmethod
    def open_partition_raw_writer(self, disk_id: str, part_index: int): ...

    @abstractmethod
    def flush_disk(self, disk_id: str) -> None: ...


def get_platform_backend(mock_root: Optional[Path] = None) -> DiskBackend:
    if mock_root is not None:
        from lineboot.core.platform.mock import MockDiskBackend

        return MockDiskBackend(mock_root)
    if os.name == "nt":
        from lineboot.core.platform.windows import WindowsDiskBackend

        return WindowsDiskBackend()
    from lineboot.core.platform.linux import LinuxDiskBackend

    return LinuxDiskBackend()
