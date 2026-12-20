from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional


class CpuArch(str, Enum):
    LOONGARCH64 = "loongarch64"
    ARM64 = "arm64"
    X86_64 = "x86_64"
    UNKNOWN = "unknown"

    @property
    def display_label(self) -> str:
        if self == CpuArch.LOONGARCH64:
            return "LoongArch64"
        if self == CpuArch.ARM64:
            return "ARM64"
        if self == CpuArch.X86_64:
            return "x86_64"
        return "未知架构"

    @property
    def cn_hint(self) -> str:
        if self == CpuArch.LOONGARCH64:
            return "龙芯"
        if self == CpuArch.ARM64:
            return "华为麒麟"
        if self == CpuArch.X86_64:
            return "常规/兆芯"
        return "通用"


class Zone(str, Enum):
    VENTOY = "ventoy"
    TAIL = "tail"


class TailWriteMode(str, Enum):
    FAT32_EXTRACT = "fat32_extract"
    SPLIT_BOOT_RAW_ISO = "split_boot_raw_iso"
    RAW_PARTITION = "raw_partition"

    @property
    def short_badge(self) -> str:
        if self == TailWriteMode.FAT32_EXTRACT:
            return "FAT32"
        if self == TailWriteMode.SPLIT_BOOT_RAW_ISO:
            return "双区原盘"
        return "RAW"


class PartitionScanKind(str, Enum):
    EMPTY = "empty"
    READABLE_DATA = "readable_data"
    PREVIOUS_BOOT_MEDIA = "previous_boot_media"
    UNREADABLE_NONEMPTY = "unreadable_nonempty"


class TaskStatus(str, Enum):
    PENDING = "pending"
    BACKING_UP = "backing_up"
    INSTALLING_VENTOY = "installing_ventoy"
    WRITING_TAIL = "writing_tail"
    COPYING_VENTOY = "copying_ventoy"
    VERIFYING = "verifying"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def display_label(self) -> str:
        mapping = {
            TaskStatus.PENDING: "等待中",
            TaskStatus.BACKING_UP: "备份原数据",
            TaskStatus.INSTALLING_VENTOY: "写入 Ventoy",
            TaskStatus.WRITING_TAIL: "写入独立分区",
            TaskStatus.COPYING_VENTOY: "拷贝主区镜像",
            TaskStatus.VERIFYING: "校验缓存",
            TaskStatus.DONE: "完成",
            TaskStatus.FAILED: "失败",
            TaskStatus.CANCELLED: "已取消",
        }
        return mapping.get(self, self.value)


@dataclass
class IsoInfo:
    path: Path
    filename: str
    total_size: int
    max_file_size: int
    volume_label: str
    arch: CpuArch
    is_img: bool
    is_windows_iso: bool
    has_efi_dir: bool
    efi_in_eltorito: bool
    efi_boot_files: List[str]
    grub_cfg_paths: List[str]
    has_casper: bool
    kernel_hint_path: Optional[str]
    default_zone: Zone
    zone: Zone
    allow_zone_switch: bool
    img_gpt_type_guid: Optional[str]
    custom_label: Optional[str] = None


@dataclass
class PartitionInfo:
    index: int
    start_lba: int
    sector_count: int
    size_bytes: int
    type_guid: str
    name: str
    fs_type: str
    label: str
    mountpoint: Optional[str]
    uuid: Optional[str] = None


@dataclass
class DiskInfo:
    disk_id: str
    device_path: str
    model: str
    serial: str
    size_bytes: int
    bus_type: str
    is_removable_usb: bool
    is_system: bool
    is_boot: bool
    partitions: List[PartitionInfo] = field(default_factory=list)


@dataclass
class LocalVolumeInfo:
    mountpoint: Path
    disk_id: str
    label: str
    total_bytes: int
    free_bytes: int
    is_system_drive: bool
    is_fixed: bool
    is_readonly: bool


@dataclass
class PlannedPartition:
    role: str  # "ventoy_main", "vtoyefi", "tail_fat32", "tail_boot_stub", "tail_raw_iso", "tail_raw_img"
    name: str
    size_bytes: int
    type_guid: str
    fs_hint: str
    source_image: Optional[IsoInfo] = None
    write_mode: Optional[TailWriteMode] = None
    is_boot_entry: bool = False
    arch: CpuArch = CpuArch.UNKNOWN
    efi_rel_path: Optional[str] = None


@dataclass
class DiskLayoutPlan:
    disk_size_bytes: int
    ventoy_main_bytes: int
    ventoy_efi_bytes: int
    ventoy_reserve_mb: int
    ventoy_images: List[IsoInfo]
    tail_images: List[IsoInfo]
    tail_partitions: List[PlannedPartition]
    min_required_disk_bytes: int
    shortfall_bytes: int
    fits_disk: bool
    should_disable_vtoyefi_arm64: bool
    same_arch_groups: Dict[CpuArch, List[PlannedPartition]] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


@dataclass
class PartitionScanResult:
    partition: PartitionInfo
    kind: PartitionScanKind
    file_count: int = 0
    total_bytes: int = 0
    detected_fs: str = ""
    note: str = ""


@dataclass
class DiskScanReport:
    disk: DiskInfo
    partition_results: List[PartitionScanResult]
    has_readable_data: bool
    has_unreadable_nonempty: bool
    total_files: int
    total_bytes: int
    needs_confirmation: bool


@dataclass
class BackupDecision:
    mode: str  # "none", "auto", "custom", "skip"
    dest_folder: Optional[Path] = None
    confirmed_skip: bool = False


@dataclass
class BackupReceipt:
    disk_id: str
    dest_folder: Path
    files_copied: int
    bytes_copied: int
    verified: bool


@dataclass
class MasterDiskSummary:
    disk: DiskInfo
    ventoy_part_index: int
    ventoy_used_bytes: int
    ventoy_file_count: int
    ventoy_files: List[str]
    vtoyefi_part_index: int
    vtoyefi_arm64_disabled: bool
    tail_partitions: List[PartitionInfo]
    tail_total_bytes: int
    tail_reserve_mb: int
    min_target_bytes: int


@dataclass
class TaskProgress:
    disk_id: str
    status: TaskStatus
    progress: float  # 0.0 .. 1.0
    message: str
    bytes_done: int = 0
    bytes_total: int = 0


@dataclass
class TaskResult:
    disk_id: str
    status: TaskStatus
    message: str
    backup_receipt: Optional[BackupReceipt] = None
    error: Optional[str] = None


@dataclass
class PartitionDiagRecord:
    part_index: int
    part_name: str
    env_vars: Dict[str, str]
    log_files: Dict[str, str]
    stage: str
    severity: str  # "info", "ok", "warn", "error"
    title: str
    advice: List[str] = field(default_factory=list)


@dataclass
class UsbDiagReport:
    disk: DiskInfo
    partition_records: List[PartitionDiagRecord]
    ventoy_logs: Dict[str, str]
    summary_severity: str
    summary_title: str
    summary_advice: List[str] = field(default_factory=list)


@dataclass
class FreeGap:
    start_lba: int
    sector_count: int
    size_bytes: int
    adjacent_to_vtoyefi: bool


@dataclass
class ManagedTailItem:
    item_id: str
    display_name: str
    write_mode: TailWriteMode
    arch: CpuArch
    part_indices: List[int]
    start_lba: int
    end_lba: int
    size_bytes: int
    boot_part_index: Optional[int] = None
    efi_rel_path: Optional[str] = None
    volume_token: Optional[str] = None


@dataclass
class ManagedVentoyFile:
    rel_path: str
    filename: str
    size_bytes: int


@dataclass
class ManagedDiskInfo:
    disk: DiskInfo
    ventoy_fs: str
    ventoy_size_bytes: int
    ventoy_used_bytes: int
    ventoy_min_shrink_bytes: int
    ventoy_shrinkable_bytes: int
    can_shrink_main: bool
    vtoyefi_part: PartitionInfo
    vtoyefi_arm64_disabled: bool
    ventoy_files: List[ManagedVentoyFile]
    tail_items: List[ManagedTailItem]
    free_gaps: List[FreeGap]
    adjacent_gap_bytes: int
    total_free_gap_bytes: int
    warnings: List[str] = field(default_factory=list)


@dataclass
class IncrementalPlacementPlan:
    strategy: str  # "ventoy_copy" | "reuse_gap" | "shrink_ntfs" | "insufficient"
    target_start_lba: int
    required_bytes: int
    shrink_bytes: int
    shortfall_bytes: int
    reason: str
