from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from lineboot.core.backup_manager import IGNORED_SYSTEM_ENTRIES
from lineboot.core.boot_diag import parse_grubenv_bytes
from lineboot.core.fat32_tools import (
    inject_same_arch_chainload_entries,
    remove_same_arch_chainload_entries,
)
from lineboot.core.fat_reader import StreamFatReader
from lineboot.core.flash_engine import (
    copy_file_verified,
    install_vtoyefi_loongarch_bridge,
    remove_vtoyefi_loongarch_bridge,
    write_planned_tail_partition,
)
from lineboot.core.iso_inspector import GPT_TYPE_ESP, GPT_TYPE_LINUX_FS
from lineboot.core.models import (
    CpuArch,
    DiskInfo,
    FreeGap,
    IncrementalPlacementPlan,
    IsoInfo,
    ManagedDiskInfo,
    ManagedTailItem,
    ManagedVentoyFile,
    PartitionInfo,
    PlannedPartition,
    TailWriteMode,
    TaskProgress,
    TaskResult,
    TaskStatus,
    Zone,
)
from lineboot.core.planner import (
    ALIGN_1MIB,
    BOOT_STUB_BYTES,
    SECTOR_SIZE,
    VTOYEFI_BYTES,
    _default_efi_rel_path,
    align_down_1mib,
    align_up_1mib,
    choose_tail_write_mode,
    generate_gpt_partition_name,
)
from lineboot.core.platform.base import DiskBackend, assert_safe_target_disk
from lineboot.core.ventoy_native import ALIGN_1MIB_SECTORS, GPT_RESERVED_SECTORS

_IGNORED_LOWER = frozenset(x.lower() for x in IGNORED_SYSTEM_ENTRIES)
_MIN_GAP_BYTES = ALIGN_1MIB
_VENTOY_COPY_HEADROOM = 32 * ALIGN_1MIB


def is_vtoyefi_partition(part: PartitionInfo) -> bool:
    return (
        part.label.upper() == "VTOYEFI"
        or part.name.upper() == "VTOYEFI"
        or (part.size_bytes == VTOYEFI_BYTES and part.type_guid.upper() == GPT_TYPE_ESP.upper())
    )


def compute_tail_free_gaps(disk: DiskInfo, vtoyefi: PartitionInfo) -> Tuple[List[FreeGap], int]:
    """Scan free 1 MiB-aligned intervals between VTOYEFI and backup GPT."""
    total_sectors = disk.size_bytes // SECTOR_SIZE
    usable_end_lba = total_sectors - GPT_RESERVED_SECTORS - 1
    vtoy_end_lba = vtoyefi.start_lba + vtoyefi.sector_count - 1
    tail_parts = sorted([p for p in disk.partitions if p.index >= 3], key=lambda p: (p.start_lba, p.index))

    def _emit_gap(raw_start: int, raw_end: int, adj_flag: bool) -> Optional[FreeGap]:
        if raw_end < raw_start:
            return None
        aligned_start = ((raw_start + ALIGN_1MIB_SECTORS - 1) // ALIGN_1MIB_SECTORS) * ALIGN_1MIB_SECTORS
        # Keep length a multiple of 1 MiB (ALIGN_1MIB_SECTORS)
        avail = raw_end - aligned_start + 1
        aligned_sectors = (avail // ALIGN_1MIB_SECTORS) * ALIGN_1MIB_SECTORS
        if aligned_sectors * SECTOR_SIZE < _MIN_GAP_BYTES:
            return None
        return FreeGap(
            start_lba=aligned_start,
            sector_count=aligned_sectors,
            size_bytes=aligned_sectors * SECTOR_SIZE,
            adjacent_to_vtoyefi=adj_flag,
        )

    gaps: List[FreeGap] = []
    cursor = vtoy_end_lba + 1
    first_interval = True
    for part in tail_parts:
        if part.start_lba > cursor:
            g = _emit_gap(cursor, part.start_lba - 1, first_interval)
            if g is not None:
                gaps.append(g)
        part_end = part.start_lba + part.sector_count - 1
        if part_end + 1 > cursor:
            cursor = part_end + 1
        first_interval = False

    if cursor <= usable_end_lba:
        g = _emit_gap(cursor, usable_end_lba, first_interval)
        if g is not None:
            gaps.append(g)

    adjacent_bytes = sum(g.size_bytes for g in gaps if g.adjacent_to_vtoyefi)
    return gaps, adjacent_bytes


def build_tail_plan_for_image(
    iso: IsoInfo,
    seq: int,
    forced_mode: Optional[TailWriteMode] = None,
) -> List[PlannedPartition]:
    """Build planned tail partition(s) for a single image using planner sizing rules."""
    mode = choose_tail_write_mode(iso, forced=forced_mode)
    base_name = generate_gpt_partition_name(iso, seq)
    efi_rel = _default_efi_rel_path(iso)

    if mode == TailWriteMode.FAT32_EXTRACT:
        pad = max(128 * ALIGN_1MIB, int(iso.total_size * 0.05))
        part_size = align_up_1mib(iso.total_size + pad)
        return [
            PlannedPartition(
                role="tail_fat32",
                name=base_name[:36],
                size_bytes=part_size,
                type_guid=GPT_TYPE_ESP,
                fs_hint="FAT32",
                source_image=iso,
                write_mode=mode,
                is_boot_entry=True,
                arch=iso.arch,
                efi_rel_path=efi_rel,
            )
        ]

    if mode == TailWriteMode.SPLIT_BOOT_RAW_ISO:
        boot_name = (base_name[:31] + "-BOOT")[:36]
        iso_name = (base_name[:32] + "-ISO")[:36]
        raw_size = align_up_1mib(iso.total_size)
        return [
            PlannedPartition(
                role="tail_boot_stub",
                name=boot_name,
                size_bytes=BOOT_STUB_BYTES,
                type_guid=GPT_TYPE_ESP,
                fs_hint="FAT32",
                source_image=iso,
                write_mode=mode,
                is_boot_entry=True,
                arch=iso.arch,
                efi_rel_path=efi_rel,
            ),
            PlannedPartition(
                role="tail_raw_iso",
                name=iso_name,
                size_bytes=raw_size,
                type_guid=GPT_TYPE_LINUX_FS,
                fs_hint="ISO9660",
                source_image=iso,
                write_mode=mode,
                is_boot_entry=False,
                arch=iso.arch,
                efi_rel_path=None,
            ),
        ]

    raw_size = align_up_1mib(iso.total_size)
    raw_guid = iso.img_gpt_type_guid or GPT_TYPE_LINUX_FS
    is_esp = raw_guid.upper() == GPT_TYPE_ESP.upper()
    return [
        PlannedPartition(
            role="tail_raw_img",
            name=base_name[:36],
            size_bytes=raw_size,
            type_guid=raw_guid,
            fs_hint="RAW",
            source_image=iso,
            write_mode=TailWriteMode.RAW_PARTITION,
            is_boot_entry=is_esp and iso.arch != CpuArch.UNKNOWN,
            arch=iso.arch,
            efi_rel_path=efi_rel if is_esp else None,
        )
    ]


def plan_incremental_addition(
    info: ManagedDiskInfo,
    iso: IsoInfo,
    forced_mode: Optional[TailWriteMode] = None,
) -> IncrementalPlacementPlan:
    """Plan how to add one image onto an existing LineBoot USB without reformatting."""
    if iso.zone == Zone.VENTOY and not iso.is_img:
        free_bytes = max(0, info.ventoy_size_bytes - info.ventoy_used_bytes)
        required = iso.total_size + _VENTOY_COPY_HEADROOM
        if free_bytes >= required:
            return IncrementalPlacementPlan(
                strategy="ventoy_copy",
                target_start_lba=0,
                required_bytes=iso.total_size,
                shrink_bytes=0,
                shortfall_bytes=0,
                reason="直接拷贝至 Ventoy 主区（不动分区表）",
            )
        return IncrementalPlacementPlan(
            strategy="insufficient",
            target_start_lba=0,
            required_bytes=required,
            shrink_bytes=0,
            shortfall_bytes=required - free_bytes,
            reason="Ventoy 主区剩余空间不足（可先删除旧主区镜像）",
        )

    parts_plan = build_tail_plan_for_image(iso, 1, forced_mode=forced_mode)
    required_bytes = sum(p.size_bytes for p in parts_plan)

    # 1. Best-fit free gap reuse (never shrinks NTFS unnecessarily)
    candidates = [g for g in info.free_gaps if g.size_bytes >= required_bytes]
    if candidates:
        best = min(candidates, key=lambda g: g.size_bytes)
        return IncrementalPlacementPlan(
            strategy="reuse_gap",
            target_start_lba=best.start_lba,
            required_bytes=required_bytes,
            shrink_bytes=0,
            shortfall_bytes=0,
            reason="复用盘尾已有空位（无需压缩主区）",
        )

    # 2. Shrink NTFS main zone + relocate VTOYEFI left (reusing any gap already right after VTOYEFI)
    if info.can_shrink_main:
        need_shrink = align_up_1mib(max(0, required_bytes - info.adjacent_gap_bytes))
        if need_shrink <= info.ventoy_shrinkable_bytes:
            old_p2_end = info.vtoyefi_part.start_lba + info.vtoyefi_part.sector_count - 1
            new_p2_end = old_p2_end - (need_shrink // SECTOR_SIZE)
            return IncrementalPlacementPlan(
                strategy="shrink_ntfs",
                target_start_lba=new_p2_end + 1,
                required_bytes=required_bytes,
                shrink_bytes=need_shrink,
                shortfall_bytes=0,
                reason=(
                    f"无损压缩 NTFS 主区 {need_shrink / (1024 ** 3):.2f} GB 并平移 VTOYEFI 后写入"
                    if need_shrink > 0
                    else "复用紧邻 VTOYEFI 空位写入"
                ),
            )
        return IncrementalPlacementPlan(
            strategy="insufficient",
            target_start_lba=0,
            required_bytes=required_bytes,
            shrink_bytes=need_shrink,
            shortfall_bytes=need_shrink - info.ventoy_shrinkable_bytes,
            reason="NTFS 主区可无损压缩空间不足（可先删除旧镜像或释放碎片）",
        )

    return IncrementalPlacementPlan(
        strategy="insufficient",
        target_start_lba=0,
        required_bytes=required_bytes,
        shrink_bytes=0,
        shortfall_bytes=required_bytes,
        reason=(
            f"当前 Ventoy 主区为 {info.ventoy_fs or '未知'}，不支持无损缩容；"
            "请先重刷一次转换为 NTFS 主区，或删除已有独立分区释放空位"
        ),
    )


def _guess_arch_from_name(name: str) -> CpuArch:
    low = (name or "").lower()
    if any(k in low for k in ("la64", "loongarch", "loongnix", "龙芯")):
        return CpuArch.LOONGARCH64
    if any(k in low for k in ("arm64", "aa64", "aarch64", "鲲鹏", "飞腾")):
        return CpuArch.ARM64
    if any(k in low for k in ("x64", "x86", "amd64", "zhaoxin", "兆芯")):
        return CpuArch.X86_64
    return CpuArch.UNKNOWN


def _probe_esp_metadata(
    backend: DiskBackend,
    disk_id: str,
    part: PartitionInfo,
) -> Tuple[CpuArch, Optional[str], Optional[str]]:
    arch = CpuArch.UNKNOWN
    efi_rel: Optional[str] = None
    token = part.uuid or part.label or None

    if part.type_guid.upper() == GPT_TYPE_ESP.upper():
        # Fast path: zero-mount streaming FAT reader over raw partition stream
        raw_ok = False
        try:
            with backend.open_partition_raw_reader(disk_id, part.index) as raw_fp:
                reader = StreamFatReader(raw_fp)
                raw_ok = True
                if not token:
                    token = reader.volume_uuid or reader.volume_label or None
                entries = reader.list_dir("EFI/BOOT")
                names = {name.upper(): name for name, is_dir, _c, _s in entries if not is_dir}
                for target, mapped_arch in (
                    ("BOOTLOONGARCH64.EFI", CpuArch.LOONGARCH64),
                    ("BOOTLOONGARCH.EFI", CpuArch.LOONGARCH64),
                    ("BOOTAA64.EFI", CpuArch.ARM64),
                    ("BOOTX64.EFI", CpuArch.X86_64),
                ):
                    if target in names:
                        arch = mapped_arch
                        efi_rel = f"/EFI/BOOT/{names[target]}"
                        break
                if arch == CpuArch.UNKNOWN:
                    env_raw = reader.read_path("EFI/BOOT/lineboot.env", max_bytes=2048)
                    if env_raw:
                        raw_arch = parse_grubenv_bytes(env_raw).get("lb_arch", "").lower()
                        if raw_arch == "loongarch64":
                            arch = CpuArch.LOONGARCH64
                        elif raw_arch == "arm64":
                            arch = CpuArch.ARM64
                        elif raw_arch == "x86_64":
                            arch = CpuArch.X86_64
        except Exception:
            raw_ok = False

        if not raw_ok:
            mnt: Optional[Path] = None
            try:
                mnt = backend.mount_partition(disk_id, part.index)
                efi_boot = mnt / "EFI" / "BOOT"
                if not efi_boot.exists():
                    efi_boot = mnt / "efi" / "boot"
                if efi_boot.exists():
                    names = {f.name.upper(): f.name for f in efi_boot.iterdir() if f.is_file()}
                    for target, mapped_arch in (
                        ("BOOTLOONGARCH64.EFI", CpuArch.LOONGARCH64),
                        ("BOOTLOONGARCH.EFI", CpuArch.LOONGARCH64),
                        ("BOOTAA64.EFI", CpuArch.ARM64),
                        ("BOOTX64.EFI", CpuArch.X86_64),
                    ):
                        if target in names:
                            arch = mapped_arch
                            efi_rel = f"/EFI/BOOT/{names[target]}"
                            break
                env_path = mnt / "EFI" / "BOOT" / "lineboot.env"
                if env_path.exists():
                    env_vars = parse_grubenv_bytes(env_path.read_bytes())
                    raw_arch = env_vars.get("lb_arch", "").lower()
                    if arch == CpuArch.UNKNOWN and raw_arch:
                        if raw_arch == "loongarch64":
                            arch = CpuArch.LOONGARCH64
                        elif raw_arch == "arm64":
                            arch = CpuArch.ARM64
                        elif raw_arch == "x86_64":
                            arch = CpuArch.X86_64
            except Exception:
                pass
            finally:
                if mnt is not None:
                    try:
                        backend.unmount_partition(disk_id, part.index, mnt)
                    except Exception:
                        pass

    if arch == CpuArch.UNKNOWN:
        arch = _guess_arch_from_name(part.name)
    return arch, efi_rel, token


def _group_tail_items(backend: DiskBackend, disk_id: str, disk: DiskInfo) -> List[ManagedTailItem]:
    tail_parts = sorted([p for p in disk.partitions if p.index >= 3], key=lambda p: (p.start_lba, p.index))
    items: List[ManagedTailItem] = []
    i = 0
    while i < len(tail_parts):
        p = tail_parts[i]
        paired = False
        if i + 1 < len(tail_parts):
            nxt = tail_parts[i + 1]
            p_end = p.start_lba + p.sector_count - 1
            adjacent_gap_sectors = nxt.start_lba - (p_end + 1)
            is_boot_stub = (
                p.type_guid.upper() == GPT_TYPE_ESP.upper()
                and p.size_bytes <= 128 * ALIGN_1MIB
                and (
                    p.name.upper().endswith("-BOOT")
                    or (
                        nxt.type_guid.upper() == GPT_TYPE_LINUX_FS.upper()
                        and 0 <= adjacent_gap_sectors <= ALIGN_1MIB_SECTORS
                    )
                )
            )
            if is_boot_stub:
                arch, efi_rel, token = _probe_esp_metadata(backend, disk_id, p)
                disp = p.name[:-5] if p.name.upper().endswith("-BOOT") else (p.name or f"Part {p.index}")
                nxt_end = nxt.start_lba + nxt.sector_count - 1
                items.append(
                    ManagedTailItem(
                        item_id=f"p{p.index}_p{nxt.index}",
                        display_name=disp,
                        write_mode=TailWriteMode.SPLIT_BOOT_RAW_ISO,
                        arch=arch,
                        part_indices=[p.index, nxt.index],
                        start_lba=p.start_lba,
                        end_lba=nxt_end,
                        size_bytes=p.size_bytes + nxt.size_bytes,
                        boot_part_index=p.index,
                        efi_rel_path=efi_rel,
                        volume_token=token,
                    )
                )
                i += 2
                paired = True
        if paired:
            continue

        is_esp = p.type_guid.upper() == GPT_TYPE_ESP.upper()
        if is_esp:
            arch, efi_rel, token = _probe_esp_metadata(backend, disk_id, p)
            mode = TailWriteMode.FAT32_EXTRACT
            boot_idx: Optional[int] = p.index
        else:
            arch = _guess_arch_from_name(p.name)
            efi_rel = None
            token = None
            mode = TailWriteMode.RAW_PARTITION
            boot_idx = None

        items.append(
            ManagedTailItem(
                item_id=f"p{p.index}",
                display_name=p.name or f"Part {p.index}",
                write_mode=mode,
                arch=arch,
                part_indices=[p.index],
                start_lba=p.start_lba,
                end_lba=p.start_lba + p.sector_count - 1,
                size_bytes=p.size_bytes,
                boot_part_index=boot_idx,
                efi_rel_path=efi_rel,
                volume_token=token,
            )
        )
        i += 1
    return items


def inspect_managed_disk(backend: DiskBackend, disk_id: str) -> ManagedDiskInfo:
    """Inspect an existing LineBoot GPT+Ventoy USB for lossless incremental management."""
    disk = backend.get_disk_info(disk_id)
    parts_by_idx = {p.index: p for p in disk.partitions}
    if 1 not in parts_by_idx or 2 not in parts_by_idx:
        raise ValueError("所选 U 盘不是有效的 Ventoy GPT 启动盘（缺少分区 1 或分区 2 VTOYEFI）")
    p1 = parts_by_idx[1]
    p2 = parts_by_idx[2]
    if not is_vtoyefi_partition(p2):
        raise ValueError("所选 U 盘分区 2 不是 VTOYEFI，无法进入增量管理")

    warnings: List[str] = []
    ventoy_files: List[ManagedVentoyFile] = []
    ventoy_used = 0
    v_mnt = backend.mount_partition(disk_id, 1)
    try:
        stack: List[Tuple[str, str, bool]] = [(str(v_mnt), "", True)]
        while stack:
            cur_dir, rel_prefix, is_root = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        name = entry.name
                        if is_root and name.lower() in _IGNORED_LOWER:
                            continue
                        if is_root and name.upper() == "LINEBOOT_LOGS":
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                                stack.append((entry.path, sub_rel, False))
                            elif entry.is_file(follow_symlinks=False):
                                sz = entry.stat(follow_symlinks=False).st_size
                                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                                ventoy_files.append(ManagedVentoyFile(rel_path=rel, filename=name, size_bytes=sz))
                                ventoy_used += sz
                        except OSError:
                            continue
            except OSError:
                continue
    finally:
        backend.unmount_partition(disk_id, 1, v_mnt)
    ventoy_files.sort(key=lambda f: f.rel_path.lower())

    p1_adjacent = p1.start_lba + p1.sector_count == p2.start_lba
    ventoy_fs = (p1.fs_type or "").upper()
    can_shrink = ventoy_fs == "NTFS" and p1_adjacent
    min_shrink = p1.size_bytes
    shrinkable = 0
    if can_shrink:
        try:
            min_shrink = backend.get_partition_shrink_min_bytes(disk_id, 1)
            shrinkable = align_down_1mib(max(0, p1.size_bytes - min_shrink))
        except Exception as exc:
            can_shrink = False
            warnings.append(f"无法读取 NTFS 可压缩上限：{exc}")
    else:
        if ventoy_fs != "NTFS":
            warnings.append(
                f"Ventoy 主区当前为 {ventoy_fs or '未知'}，不支持无损缩容；重刷一次转为 NTFS 后即可随时切分"
            )
        if not p1_adjacent:
            warnings.append("VTOYEFI 与 Ventoy 主区不相邻，无法自动压缩平移")

    tail_items = _group_tail_items(backend, disk_id, disk)
    free_gaps, adjacent_gap_bytes = compute_tail_free_gaps(disk, p2)
    total_gap_bytes = sum(g.size_bytes for g in free_gaps)
    arm64_disabled = backend.get_vtoyefi_arm64_disabled(disk_id)

    return ManagedDiskInfo(
        disk=disk,
        ventoy_fs=ventoy_fs,
        ventoy_size_bytes=p1.size_bytes,
        ventoy_used_bytes=ventoy_used,
        ventoy_min_shrink_bytes=min_shrink,
        ventoy_shrinkable_bytes=shrinkable,
        can_shrink_main=can_shrink,
        vtoyefi_part=p2,
        vtoyefi_arm64_disabled=arm64_disabled,
        ventoy_files=ventoy_files,
        tail_items=tail_items,
        free_gaps=free_gaps,
        adjacent_gap_bytes=adjacent_gap_bytes,
        total_free_gap_bytes=total_gap_bytes,
        warnings=warnings,
    )


def sync_tail_boot_state(
    backend: DiskBackend,
    disk_id: str,
    shield_vtoyefi_arm64: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
) -> None:
    """Refresh same-arch chainload grub.cfg entries and VTOYEFI ARM64 shield state."""
    info = inspect_managed_disk(backend, disk_id)
    groups: Dict[CpuArch, List[ManagedTailItem]] = {}
    for item in info.tail_items:
        if item.boot_part_index is not None and item.arch != CpuArch.UNKNOWN:
            groups.setdefault(item.arch, []).append(item)

    for arch, group in groups.items():
        group.sort(key=lambda it: it.start_lba)
        primary = group[0]
        peers: List[Tuple[str, str, str]] = []
        for peer in group[1:]:
            if peer.volume_token and peer.efi_rel_path:
                peers.append((peer.display_name, peer.volume_token, peer.efi_rel_path))
        if primary.boot_part_index is not None:
            mnt = backend.mount_partition(disk_id, primary.boot_part_index)
            try:
                inject_same_arch_chainload_entries(mnt, peers)
            finally:
                backend.unmount_partition(disk_id, primary.boot_part_index, mnt)
            if log_cb is not None:
                if peers:
                    log_cb(f"[{disk_id}] 已刷新 {arch.display_label} 首个引导区的 {len(peers)} 个跳转项")
                else:
                    log_cb(f"[{disk_id}] 已清理 {arch.display_label} 引导区中多余的跳转项")
        for non_primary in group[1:]:
            if non_primary.boot_part_index is not None:
                mnt = backend.mount_partition(disk_id, non_primary.boot_part_index)
                try:
                    remove_same_arch_chainload_entries(mnt)
                finally:
                    backend.unmount_partition(disk_id, non_primary.boot_part_index, mnt)

    has_arm64 = any(it.arch == CpuArch.ARM64 for it in info.tail_items)
    want_disabled = bool(has_arm64 and shield_vtoyefi_arm64)
    if info.vtoyefi_arm64_disabled != want_disabled:
        backend.toggle_vtoyefi_arm64(disk_id, want_disabled)
        if log_cb is not None:
            state_txt = "隐藏" if want_disabled else "恢复"
            log_cb(f"[{disk_id}] 已自动{state_txt} VTOYEFI/EFI/BOOT/BOOTAA64.EFI")

    la_group = groups.get(CpuArch.LOONGARCH64, [])
    if la_group and la_group[0].boot_part_index is not None:
        install_vtoyefi_loongarch_bridge(
            backend,
            disk_id,
            la_group[0].boot_part_index,
            fallback_token=la_group[0].volume_token,
            log_cb=log_cb,
        )
    else:
        remove_vtoyefi_loongarch_bridge(backend, disk_id, log_cb=log_cb)


class IncrementalUsbManager:
    """Lossless add/delete/reclaim manager for existing LineBoot GPT+Ventoy USB drives."""

    def __init__(self, backend: DiskBackend) -> None:
        self.backend = backend

    def _emit(
        self,
        progress_cb: Optional[Callable[[TaskProgress], None]],
        disk_id: str,
        status: TaskStatus,
        progress: float,
        message: str,
        bytes_done: int = 0,
        bytes_total: int = 0,
    ) -> None:
        if progress_cb is not None:
            progress_cb(
                TaskProgress(
                    disk_id=disk_id,
                    status=status,
                    progress=max(0.0, min(1.0, progress)),
                    message=message,
                    bytes_done=bytes_done,
                    bytes_total=bytes_total,
                )
            )

    def _log(self, log_cb: Optional[Callable[[str], None]], msg: str) -> None:
        if log_cb is not None:
            log_cb(msg)

    def add_images(
        self,
        disk_id: str,
        images: List[IsoInfo],
        mode_overrides: Optional[Dict[str, TailWriteMode]] = None,
        shield_vtoyefi_arm64: bool = True,
        enable_boot_logging: bool = True,
        progress_cb: Optional[Callable[[TaskProgress], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
        cancel_event=None,
    ) -> TaskResult:
        if not images:
            return TaskResult(disk_id, TaskStatus.DONE, "无待追加镜像")
        try:
            disk = self.backend.get_disk_info(disk_id)
            assert_safe_target_disk(disk)
            overrides = mode_overrides or {}
            total_imgs = len(images)
            used_fat_labels = {
                (p.label or "").lower() for p in disk.partitions if p.label
            }
            seq_base = len(disk.partitions) + 1
            touched_tail = False

            for idx, iso in enumerate(images):
                if cancel_event is not None and cancel_event.is_set():
                    return TaskResult(disk_id, TaskStatus.CANCELLED, "已取消")
                base_frac = idx / float(total_imgs)
                span = 0.9 / float(total_imgs)

                info = inspect_managed_disk(self.backend, disk_id)
                forced = overrides.get(str(iso.path)) or overrides.get(iso.filename)
                plan = plan_incremental_addition(info, iso, forced_mode=forced)
                if plan.strategy == "insufficient":
                    raise RuntimeError(f"{iso.filename}: {plan.reason}")

                if plan.strategy == "ventoy_copy":
                    self._emit(
                        progress_cb,
                        disk_id,
                        TaskStatus.COPYING_VENTOY,
                        base_frac,
                        f"正在拷贝主区镜像: {iso.filename}",
                    )
                    v_mnt = self.backend.mount_partition(disk_id, 1)
                    try:
                        def _cp(d_b: int, t_b: int, _b: float = base_frac, _s: float = span, _n: str = iso.filename) -> None:
                            sub = (d_b / t_b) if t_b > 0 else 1.0
                            self._emit(
                                progress_cb,
                                disk_id,
                                TaskStatus.COPYING_VENTOY,
                                _b + _s * sub,
                                f"拷贝主区 {_n}: {int(sub * 100)}%",
                                d_b,
                                t_b,
                            )

                        copy_file_verified(iso.path, v_mnt / iso.filename, progress_cb=_cp, cancel_event=cancel_event)
                    finally:
                        self.backend.unmount_partition(disk_id, 1, v_mnt)
                    self._log(log_cb, f"[{disk_id}] 已直接拷贝主区镜像: {iso.filename}")
                    continue

                # Tail addition: either reuse existing gap or shrink NTFS + slide VTOYEFI left
                if plan.strategy == "shrink_ntfs" and plan.shrink_bytes > 0:
                    self._emit(
                        progress_cb,
                        disk_id,
                        TaskStatus.WRITING_TAIL,
                        base_frac + span * 0.05,
                        f"正在无损压缩 NTFS 主区并平移 VTOYEFI…",
                    )
                    self._log(
                        log_cb,
                        f"[{disk_id}] 无损压缩 NTFS 主区 {plan.shrink_bytes / (1024 ** 2):.0f} MiB 并左移 VTOYEFI",
                    )
                    self.backend.shrink_ntfs_and_relocate_vtoyefi(disk_id, plan.shrink_bytes)

                part_plans = build_tail_plan_for_image(iso, seq_base + idx, forced_mode=forced)
                cursor_lba = plan.target_start_lba
                for p_idx, pp in enumerate(part_plans):
                    if cancel_event is not None and cancel_event.is_set():
                        return TaskResult(disk_id, TaskStatus.CANCELLED, "已取消")
                    p_frac = base_frac + span * (0.2 + 0.7 * (p_idx / max(1, len(part_plans))))
                    self._emit(
                        progress_cb,
                        disk_id,
                        TaskStatus.WRITING_TAIL,
                        p_frac,
                        f"正在写入独立分区: {pp.name}",
                    )
                    created, _entry = write_planned_tail_partition(
                        self.backend,
                        disk_id,
                        pp,
                        used_fat_labels,
                        start_lba=cursor_lba,
                        enable_boot_logging=enable_boot_logging,
                        cancel_event=cancel_event,
                        log_cb=log_cb,
                    )
                    cursor_lba = created.start_lba + created.sector_count
                touched_tail = True

            if touched_tail:
                self._emit(progress_cb, disk_id, TaskStatus.VERIFYING, 0.93, "正在刷新引导菜单与防冲突状态…")
                sync_tail_boot_state(
                    self.backend,
                    disk_id,
                    shield_vtoyefi_arm64=shield_vtoyefi_arm64,
                    log_cb=log_cb,
                )

            self._emit(progress_cb, disk_id, TaskStatus.VERIFYING, 0.97, "正在刷写磁盘缓存…")
            self.backend.flush_disk(disk_id)
            self._emit(progress_cb, disk_id, TaskStatus.DONE, 1.0, "增量写入完成")
            return TaskResult(disk_id, TaskStatus.DONE, f"已无损追加 {total_imgs} 个镜像")
        except InterruptedError:
            self._emit(progress_cb, disk_id, TaskStatus.CANCELLED, 0.0, "已取消")
            return TaskResult(disk_id, TaskStatus.CANCELLED, "已取消")
        except Exception as exc:
            msg = str(exc)
            self._log(log_cb, f"[{disk_id}] 增量写入失败: {msg}")
            self._emit(progress_cb, disk_id, TaskStatus.FAILED, 0.0, msg)
            return TaskResult(disk_id, TaskStatus.FAILED, msg, error=msg)

    def delete_tail_item(
        self,
        disk_id: str,
        item_id: str,
        reclaim_if_adjacent: bool = False,
        shield_vtoyefi_arm64: bool = True,
        progress_cb: Optional[Callable[[TaskProgress], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> TaskResult:
        try:
            disk = self.backend.get_disk_info(disk_id)
            assert_safe_target_disk(disk)
            info = inspect_managed_disk(self.backend, disk_id)
            target = next((it for it in info.tail_items if it.item_id == item_id), None)
            if target is None:
                raise RuntimeError(f"未找到指定的末尾独立分区项: {item_id}")

            self._emit(progress_cb, disk_id, TaskStatus.WRITING_TAIL, 0.25, f"正在删除: {target.display_name}")
            for p_idx in sorted(target.part_indices, reverse=True):
                self.backend.delete_gpt_partition(disk_id, p_idx)
            self._log(log_cb, f"[{disk_id}] 已删除末尾独立分区项: {target.display_name} ({target.part_indices})")

            self._emit(progress_cb, disk_id, TaskStatus.VERIFYING, 0.6, "正在刷新引导跳转菜单…")
            sync_tail_boot_state(
                self.backend,
                disk_id,
                shield_vtoyefi_arm64=shield_vtoyefi_arm64,
                log_cb=log_cb,
            )

            if reclaim_if_adjacent:
                refreshed = inspect_managed_disk(self.backend, disk_id)
                if refreshed.can_shrink_main and refreshed.adjacent_gap_bytes >= _MIN_GAP_BYTES:
                    self.reclaim_adjacent_gap(disk_id, progress_cb=progress_cb, log_cb=log_cb)
                    return TaskResult(disk_id, TaskStatus.DONE, f"已删除 {target.display_name} 并回收空位至主区")

            self.backend.flush_disk(disk_id)
            self._emit(progress_cb, disk_id, TaskStatus.DONE, 1.0, "删除完成")
            return TaskResult(disk_id, TaskStatus.DONE, f"已删除 {target.display_name}")
        except Exception as exc:
            msg = str(exc)
            self._log(log_cb, f"[{disk_id}] 删除失败: {msg}")
            self._emit(progress_cb, disk_id, TaskStatus.FAILED, 0.0, msg)
            return TaskResult(disk_id, TaskStatus.FAILED, msg, error=msg)

    def delete_ventoy_file(
        self,
        disk_id: str,
        rel_path: str,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> TaskResult:
        try:
            disk = self.backend.get_disk_info(disk_id)
            assert_safe_target_disk(disk)
            if not rel_path or rel_path.startswith(("/", "\\")) or ".." in Path(rel_path).parts:
                raise ValueError(f"非法文件路径: {rel_path}")

            v_mnt = self.backend.mount_partition(disk_id, 1)
            try:
                root_resolved = v_mnt.resolve()
                target = (v_mnt / rel_path).resolve()
                try:
                    target.relative_to(root_resolved)
                except ValueError as exc:
                    raise ValueError(f"拒绝越界删除: {rel_path}") from exc
                if not target.exists() or not target.is_file():
                    raise FileNotFoundError(f"文件不存在: {rel_path}")
                target.unlink()
                self._log(log_cb, f"[{disk_id}] 已删除主区文件: {rel_path}")
            finally:
                self.backend.unmount_partition(disk_id, 1, v_mnt)
            self.backend.flush_disk(disk_id)
            return TaskResult(disk_id, TaskStatus.DONE, f"已删除主区镜像 {Path(rel_path).name}")
        except Exception as exc:
            msg = str(exc)
            self._log(log_cb, f"[{disk_id}] 删除主区文件失败: {msg}")
            return TaskResult(disk_id, TaskStatus.FAILED, msg, error=msg)

    def reclaim_adjacent_gap(
        self,
        disk_id: str,
        progress_cb: Optional[Callable[[TaskProgress], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> TaskResult:
        try:
            disk = self.backend.get_disk_info(disk_id)
            assert_safe_target_disk(disk)
            info = inspect_managed_disk(self.backend, disk_id)
            if not info.can_shrink_main:
                raise RuntimeError("当前主区不是可调整大小的 NTFS 分区，无法回收空位")
            adj_gaps = [g for g in info.free_gaps if g.adjacent_to_vtoyefi]
            if not adj_gaps:
                return TaskResult(disk_id, TaskStatus.DONE, "当前没有紧邻 VTOYEFI 的空位可回收")
            gap = adj_gaps[0]
            target_p2_end_lba = gap.start_lba + gap.sector_count - 1
            self._emit(progress_cb, disk_id, TaskStatus.VERIFYING, 0.5, "正在右移 VTOYEFI 并扩容 NTFS 主区…")
            self._log(
                log_cb,
                f"[{disk_id}] 回收紧邻空位 {gap.size_bytes / (1024 ** 2):.0f} MiB 至 NTFS 主区",
            )
            self.backend.expand_ntfs_and_relocate_vtoyefi(disk_id, target_p2_end_lba)
            self.backend.flush_disk(disk_id)
            self._emit(progress_cb, disk_id, TaskStatus.DONE, 1.0, "空位已回收至 NTFS 主区")
            return TaskResult(disk_id, TaskStatus.DONE, f"已回收 {gap.size_bytes / (1024 ** 2):.0f} MiB 至主区")
        except Exception as exc:
            msg = str(exc)
            self._log(log_cb, f"[{disk_id}] 回收空位失败: {msg}")
            self._emit(progress_cb, disk_id, TaskStatus.FAILED, 0.0, msg)
            return TaskResult(disk_id, TaskStatus.FAILED, msg, error=msg)
