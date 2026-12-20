from __future__ import annotations

import re
from typing import Dict, List, Optional

from lineboot.core.iso_inspector import (
    GPT_TYPE_BASIC_DATA,
    GPT_TYPE_ESP,
    GPT_TYPE_LINUX_FS,
)
from lineboot.core.models import (
    CpuArch,
    DiskLayoutPlan,
    IsoInfo,
    PlannedPartition,
    TailWriteMode,
    Zone,
)

SECTOR_SIZE = 512
ALIGN_1MIB = 1048576
VTOYEFI_BYTES = 32 * ALIGN_1MIB
BOOT_STUB_BYTES = 64 * ALIGN_1MIB
FAT32_MAX_FILE = (1 << 32) - 1  # 4,294,967,295 bytes
FAT32_MAX_ISO_SIZE = 30 * (1024 ** 3)


def align_up_1mib(n: int) -> int:
    if n <= 0:
        return 0
    return ((n + ALIGN_1MIB - 1) // ALIGN_1MIB) * ALIGN_1MIB


def align_down_1mib(n: int) -> int:
    if n <= 0:
        return 0
    return (n // ALIGN_1MIB) * ALIGN_1MIB


def choose_tail_write_mode(iso: IsoInfo, forced: Optional[TailWriteMode] = None) -> TailWriteMode:
    if iso.is_img:
        return TailWriteMode.RAW_PARTITION
    if forced is not None:
        return forced
    if iso.max_file_size > FAT32_MAX_FILE or iso.total_size > FAT32_MAX_ISO_SIZE:
        return TailWriteMode.SPLIT_BOOT_RAW_ISO
    return TailWriteMode.FAT32_EXTRACT


def _arch_short_tag(arch: CpuArch) -> str:
    if arch == CpuArch.LOONGARCH64:
        return "LA64"
    if arch == CpuArch.ARM64:
        return "ARM64"
    if arch == CpuArch.X86_64:
        return "X64"
    return "OS"


def _default_efi_rel_path(iso: IsoInfo) -> str:
    for f in iso.efi_boot_files:
        low = f.replace("\\", "/").lower()
        if low.startswith("efi/boot/") and low.endswith(".efi"):
            return "/" + f.replace("\\", "/").lstrip("/")
    if iso.arch == CpuArch.LOONGARCH64:
        return "/EFI/BOOT/BOOTLOONGARCH64.EFI"
    if iso.arch == CpuArch.ARM64:
        return "/EFI/BOOT/BOOTAA64.EFI"
    return "/EFI/BOOT/BOOTX64.EFI"


def generate_gpt_partition_name(iso: IsoInfo, seq: int) -> str:
    if iso.custom_label:
        cleaned = iso.custom_label.strip()
        if cleaned:
            return cleaned[:36]
    fname_low = iso.filename.lower()
    if "kylin" in fname_low or "银河麒麟" in fname_low:
        prefix = "KYLIN"
    elif "uos" in fname_low or "uniontech" in fname_low or "统信" in fname_low:
        prefix = "UOS"
    elif "loongnix" in fname_low:
        prefix = "LOONGNIX"
    elif "openeuler" in fname_low:
        prefix = "EULER"
    else:
        stem = re.sub(r"[^A-Za-z0-9]", "", iso.filename.rsplit(".", 1)[0]).upper()
        prefix = stem[:10] if stem else "OS"
    tag = _arch_short_tag(iso.arch)
    return f"{prefix}-{tag}-{seq}"[:36]


def plan_disk_layout(
    images: List[IsoInfo],
    disk_size_bytes: int,
    shield_vtoyefi_arm64: bool = True,
    mode_overrides: Optional[Dict[str, TailWriteMode]] = None,
) -> DiskLayoutPlan:
    overrides = mode_overrides or {}
    ventoy_images = [img for img in images if img.zone == Zone.VENTOY and not img.is_img]
    tail_images = [img for img in images if img.zone == Zone.TAIL or img.is_img]

    ventoy_isos_bytes = sum(i.total_size for i in ventoy_images)
    if ventoy_images:
        ventoy_min_bytes = align_up_1mib(int(ventoy_isos_bytes * 1.05) + 128 * ALIGN_1MIB)
    else:
        ventoy_min_bytes = 256 * ALIGN_1MIB

    tail_partitions: List[PlannedPartition] = []
    warnings: List[str] = []

    for idx, iso in enumerate(tail_images, start=1):
        forced = overrides.get(str(iso.path)) or overrides.get(iso.filename)
        mode = choose_tail_write_mode(iso, forced=forced)
        base_name = generate_gpt_partition_name(iso, idx)
        efi_rel = _default_efi_rel_path(iso)

        if mode == TailWriteMode.FAT32_EXTRACT:
            pad = max(128 * ALIGN_1MIB, int(iso.total_size * 0.05))
            part_size = align_up_1mib(iso.total_size + pad)
            tail_partitions.append(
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
            )
        elif mode == TailWriteMode.SPLIT_BOOT_RAW_ISO:
            boot_name = (base_name[:31] + "-BOOT")[:36]
            iso_name = (base_name[:32] + "-ISO")[:36]
            raw_size = align_up_1mib(iso.total_size)
            tail_partitions.append(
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
                )
            )
            tail_partitions.append(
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
                )
            )
        else:
            raw_size = align_up_1mib(iso.total_size)
            raw_guid = iso.img_gpt_type_guid or GPT_TYPE_LINUX_FS
            is_esp = raw_guid.upper() == GPT_TYPE_ESP.upper()
            tail_partitions.append(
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
            )

    tail_total_bytes = sum(p.size_bytes for p in tail_partitions)
    if tail_partitions:
        ventoy_reserve_mb = (tail_total_bytes + 4 * ALIGN_1MIB) // ALIGN_1MIB
    else:
        ventoy_reserve_mb = 0

    reserve_bytes = ventoy_reserve_mb * ALIGN_1MIB
    min_required_disk_bytes = 2 * ALIGN_1MIB + VTOYEFI_BYTES + ventoy_min_bytes + reserve_bytes
    ventoy_main_bytes = align_down_1mib(
        max(0, disk_size_bytes - 2 * ALIGN_1MIB - VTOYEFI_BYTES - reserve_bytes)
    )

    fits_disk = disk_size_bytes >= min_required_disk_bytes and ventoy_main_bytes >= ventoy_min_bytes
    shortfall_bytes = max(0, min_required_disk_bytes - disk_size_bytes)

    should_disable_vtoyefi_arm64 = bool(
        shield_vtoyefi_arm64 and any(i.arch == CpuArch.ARM64 for i in tail_images)
    )

    grouped: Dict[CpuArch, List[PlannedPartition]] = {}
    for part in tail_partitions:
        if part.is_boot_entry and part.arch in (CpuArch.LOONGARCH64, CpuArch.ARM64, CpuArch.X86_64):
            grouped.setdefault(part.arch, []).append(part)
    same_arch_groups = {arch: parts for arch, parts in grouped.items() if len(parts) >= 2}

    if should_disable_vtoyefi_arm64:
        warnings.append("含华为麒麟 ARM64 独立分区：将自动隐藏 VTOYEFI/BOOTAA64.EFI 防抢引导")
    for arch, parts in same_arch_groups.items():
        warnings.append(
            f"含 {len(parts)} 个 {arch.cn_hint} ({arch.display_label}) 独立分区：将在首个引导区写入跳转菜单"
        )
    if any(p.role == "tail_boot_stub" for p in tail_partitions):
        warnings.append("检测到超 4GB 大文件：自动启用「64MB 引导小分区 + 原盘 ISO9660 直写」双区方案")
    if not fits_disk:
        warnings.append(f"目标盘容量不足，至少还差 {shortfall_bytes / (1024 ** 3):.2f} GB")

    return DiskLayoutPlan(
        disk_size_bytes=disk_size_bytes,
        ventoy_main_bytes=ventoy_main_bytes,
        ventoy_efi_bytes=VTOYEFI_BYTES,
        ventoy_reserve_mb=ventoy_reserve_mb,
        ventoy_images=ventoy_images,
        tail_images=tail_images,
        tail_partitions=tail_partitions,
        min_required_disk_bytes=min_required_disk_bytes,
        shortfall_bytes=shortfall_bytes,
        fits_disk=fits_disk,
        should_disable_vtoyefi_arm64=should_disable_vtoyefi_arm64,
        same_arch_groups=same_arch_groups,
        warnings=warnings,
    )
