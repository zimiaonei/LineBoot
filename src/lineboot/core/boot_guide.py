from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from lineboot.core.iso_inspector import GPT_TYPE_ESP
from lineboot.core.models import (
    CpuArch,
    DiskLayoutPlan,
    ManagedDiskInfo,
    ManagedTailItem,
    MasterDiskSummary,
    PartitionInfo,
    TailWriteMode,
)

SECURE_BOOT_STEPS: List[str] = [
    "首次在开启 Secure Boot（安全启动）的电脑上选 Partition 2 时，若出现蓝屏「Verification failed: (0x1A) Security Violation」或「Perform MOK management」，属于 Ventoy 正常首次证书校验，并非制盘失败。",
    "方式一（保持安全启动开启，每台电脑只需操作 1 次）：按回车选 OK → Enroll key from disk → VTOYEFI → ENROLL_THIS_KEY_IN_MOKMANAGER.cer → Continue → Yes → Reboot，重启后再选 Partition 2 即可进入 Ventoy。",
    "方式二（最快捷）：在开机启动菜单选 Enter Setup 进入 BIOS，将 Secure Boot（安全启动）设为 Disabled 并保存重启，再选 Partition 2 即可直接进入。",
]

GENERAL_BOOT_TIPS: List[str] = [
    "主板 BIOS 启动菜单通常不会显示分区名称，而是统一列出 Partition 1、Partition 2、Partition 3…，请按上表分区号对应选择。",
    "普通 / 兆芯 x86_64 电脑一律选择 Partition 2（VTOYEFI）；Partition 1 为镜像数据区，无引导程序，选它无法进入。",
    "龙芯 (LoongArch64) 与华为麒麟 (ARM64) 独立分区仅含对应架构引导文件，在 x86 电脑上选择无法进入属正常现象，请插到对应真机再选。",
]


@dataclass
class BootPartitionGuideRow:
    part_index: int
    role_badge: str
    name: str
    target_machine: str
    is_bootable: bool
    note: str
    size_bytes: int = 0


@dataclass
class UsbBootGuide:
    disk_title: str
    rows: List[BootPartitionGuideRow]
    ventoy_iso_names: List[str] = field(default_factory=list)
    vtoyefi_arm64_disabled: bool = False
    secure_boot_steps: List[str] = field(default_factory=lambda: list(SECURE_BOOT_STEPS))
    general_tips: List[str] = field(default_factory=lambda: list(GENERAL_BOOT_TIPS))


def _arch_target_machine(arch: CpuArch) -> str:
    if arch == CpuArch.LOONGARCH64:
        return "仅龙芯 3A5000+ (LoongArch64)"
    if arch == CpuArch.ARM64:
        return "仅华为麒麟 / 鲲鹏 (ARM64)"
    if arch == CpuArch.X86_64:
        return "x86_64 独立引导"
    return "对应架构 UEFI 主机"


def _guess_arch_from_name(name: str) -> CpuArch:
    low = (name or "").lower()
    if any(k in low for k in ("la64", "loongarch", "loongnix", "龙芯")):
        return CpuArch.LOONGARCH64
    if any(k in low for k in ("arm64", "aa64", "aarch64", "鲲鹏", "飞腾")):
        return CpuArch.ARM64
    if any(k in low for k in ("x64", "x86", "amd64", "zhaoxin", "兆芯")):
        return CpuArch.X86_64
    return CpuArch.UNKNOWN


def _summarize_iso_names(names: List[str], limit: int = 3) -> str:
    if not names:
        return ""
    head = "、".join(names[:limit])
    if len(names) > limit:
        return f"{head} 等共 {len(names)} 个"
    return head


def _build_tail_boot_note(
    part_index: int,
    arch: CpuArch,
    is_split_stub: bool,
    primary_idx: Optional[int],
) -> str:
    parts: List[str] = []
    if is_split_stub:
        parts.append("自动链式加载紧随其后的原盘 ISO9660 分区")
    if arch in (CpuArch.LOONGARCH64, CpuArch.ARM64):
        parts.append(f"x86 电脑选此项无法进入，请在对应{arch.cn_hint}真机选 Partition {part_index}")
    elif arch == CpuArch.X86_64:
        parts.append(f"x86_64 电脑可选择 Partition {part_index} 直接进入该独立分区")
    else:
        parts.append(f"请在对应架构真机上选择 Partition {part_index}")
    if primary_idx is not None and primary_idx != part_index:
        parts.append(f"也可在 Partition {primary_idx} 启动菜单内直接切换")
    return "；".join(parts)


def build_boot_guide_from_plan(
    plan: DiskLayoutPlan,
    disk_title: str = "",
) -> UsbBootGuide:
    """Build BIOS partition-number boot guide from a planned mix-flash layout."""
    ventoy_names = [img.filename for img in plan.ventoy_images]
    rows: List[BootPartitionGuideRow] = []

    p1_note = (
        f"存放 {_summarize_iso_names(ventoy_names)}；若 BIOS 列出 Partition 1 请忽略，改选 Partition 2"
        if ventoy_names
        else "暂无主区 ISO；若 BIOS 列出 Partition 1 请忽略，改选 Partition 2"
    )
    rows.append(
        BootPartitionGuideRow(
            part_index=1,
            role_badge="数据区（勿选）",
            name="Ventoy 主区 (NTFS)",
            target_machine="纯镜像存储，无引导程序",
            is_bootable=False,
            note=p1_note,
            size_bytes=plan.ventoy_main_bytes,
        )
    )

    p2_note = "装 Windows / 普通 Linux / 兆芯 x86 一律选 Partition 2"
    if plan.should_disable_vtoyefi_arm64:
        p2_note += "；已隐藏 BOOTAA64.EFI 防抢华为引导"
    if any(p.arch == CpuArch.LOONGARCH64 for p in plan.tail_partitions):
        p2_note += "；已写入龙芯桥接（昆仑 BIOS 仅显示单个 U 盘项时可直接进入）"
    rows.append(
        BootPartitionGuideRow(
            part_index=2,
            role_badge="x86 引导",
            name="VTOYEFI (Ventoy)",
            target_machine="普通 / 兆芯 x86_64 电脑",
            is_bootable=True,
            note=p2_note,
            size_bytes=plan.ventoy_efi_bytes,
        )
    )

    # First bootable partition index per arch (matches same_arch_groups ordering)
    primary_idx_by_arch: Dict[CpuArch, int] = {}
    for idx, part in enumerate(plan.tail_partitions, start=3):
        is_entry = part.role in ("tail_fat32", "tail_boot_stub") or (
            part.role == "tail_raw_img" and part.is_boot_entry
        )
        if is_entry and part.arch in plan.same_arch_groups and part.arch not in primary_idx_by_arch:
            primary_idx_by_arch[part.arch] = idx

    for idx, part in enumerate(plan.tail_partitions, start=3):
        is_entry = part.role in ("tail_fat32", "tail_boot_stub") or (
            part.role == "tail_raw_img" and part.is_boot_entry
        )
        if is_entry:
            is_stub = part.role == "tail_boot_stub"
            disp_name = f"{part.name}（引导小分区）" if is_stub else part.name
            rows.append(
                BootPartitionGuideRow(
                    part_index=idx,
                    role_badge="独立引导",
                    name=disp_name,
                    target_machine=_arch_target_machine(part.arch),
                    is_bootable=True,
                    note=_build_tail_boot_note(
                        idx,
                        part.arch,
                        is_split_stub=is_stub,
                        primary_idx=primary_idx_by_arch.get(part.arch),
                    ),
                    size_bytes=part.size_bytes,
                )
            )
        else:
            is_raw_iso = part.role == "tail_raw_iso"
            rows.append(
                BootPartitionGuideRow(
                    part_index=idx,
                    role_badge="原盘数据（勿选）",
                    name=part.name,
                    target_machine="ISO9660 原盘数据（由前一项引导）" if is_raw_iso else "原始镜像数据区",
                    is_bootable=False,
                    note="供前一个引导小分区自动读取，无需在 BIOS 手动选择",
                    size_bytes=part.size_bytes,
                )
            )

    return UsbBootGuide(
        disk_title=disk_title or "混刷方案引导对照",
        rows=rows,
        ventoy_iso_names=ventoy_names,
        vtoyefi_arm64_disabled=plan.should_disable_vtoyefi_arm64,
    )


def build_boot_guide_from_managed_disk(info: ManagedDiskInfo) -> UsbBootGuide:
    """Build BIOS partition-number boot guide using real GPT slot indices."""
    parts_by_idx: Dict[int, PartitionInfo] = {p.index: p for p in info.disk.partitions}
    ventoy_names = [f.filename for f in info.ventoy_files]
    fs_label = info.ventoy_fs or "NTFS"
    rows: List[BootPartitionGuideRow] = []

    p1_note = (
        f"存放 {_summarize_iso_names(ventoy_names)}；若 BIOS 列出 Partition 1 请忽略，改选 Partition 2"
        if ventoy_names
        else "暂无主区 ISO；若 BIOS 列出 Partition 1 请忽略，改选 Partition 2"
    )
    rows.append(
        BootPartitionGuideRow(
            part_index=1,
            role_badge="数据区（勿选）",
            name=f"Ventoy 主区 ({fs_label})",
            target_machine="纯镜像存储，无引导程序",
            is_bootable=False,
            note=p1_note,
            size_bytes=info.ventoy_size_bytes,
        )
    )

    p2_idx = info.vtoyefi_part.index
    p2_note = f"装 Windows / 普通 Linux / 兆芯 x86 一律选 Partition {p2_idx}"
    if info.vtoyefi_arm64_disabled:
        p2_note += "；已隐藏 BOOTAA64.EFI 防抢华为引导"
    if any(it.arch == CpuArch.LOONGARCH64 for it in info.tail_items):
        p2_note += "；已写入龙芯桥接（昆仑 BIOS 仅显示单个 U 盘项时可直接进入）"
    rows.append(
        BootPartitionGuideRow(
            part_index=p2_idx,
            role_badge="x86 引导",
            name="VTOYEFI (Ventoy)",
            target_machine="普通 / 兆芯 x86_64 电脑",
            is_bootable=True,
            note=p2_note,
            size_bytes=info.vtoyefi_part.size_bytes,
        )
    )

    # Identify primary boot_part_index per arch sorted by start_lba (matches sync_tail_boot_state)
    boot_groups: Dict[CpuArch, List[ManagedTailItem]] = {}
    for item in info.tail_items:
        if item.boot_part_index is not None and item.arch != CpuArch.UNKNOWN:
            boot_groups.setdefault(item.arch, []).append(item)
    primary_idx_by_arch: Dict[CpuArch, int] = {}
    for arch, group in boot_groups.items():
        if len(group) >= 2:
            group_sorted = sorted(group, key=lambda it: it.start_lba)
            if group_sorted[0].boot_part_index is not None:
                primary_idx_by_arch[arch] = group_sorted[0].boot_part_index

    for item in info.tail_items:
        if item.write_mode == TailWriteMode.SPLIT_BOOT_RAW_ISO and len(item.part_indices) >= 2:
            boot_idx, iso_idx = item.part_indices[0], item.part_indices[1]
            boot_part = parts_by_idx.get(boot_idx)
            iso_part = parts_by_idx.get(iso_idx)
            boot_sz = boot_part.size_bytes if boot_part is not None else 0
            iso_sz = iso_part.size_bytes if iso_part is not None else item.size_bytes
            iso_name = (iso_part.name if iso_part is not None and iso_part.name else f"{item.display_name}-ISO")
            rows.append(
                BootPartitionGuideRow(
                    part_index=boot_idx,
                    role_badge="独立引导",
                    name=f"{item.display_name}（引导小分区）",
                    target_machine=_arch_target_machine(item.arch),
                    is_bootable=True,
                    note=_build_tail_boot_note(
                        boot_idx,
                        item.arch,
                        is_split_stub=True,
                        primary_idx=primary_idx_by_arch.get(item.arch),
                    ),
                    size_bytes=boot_sz,
                )
            )
            rows.append(
                BootPartitionGuideRow(
                    part_index=iso_idx,
                    role_badge="原盘数据（勿选）",
                    name=iso_name,
                    target_machine="ISO9660 原盘数据（由前一项引导）",
                    is_bootable=False,
                    note=f"供 Partition {boot_idx} 引导小分区自动读取，无需在 BIOS 手动选择",
                    size_bytes=iso_sz,
                )
            )
        elif item.boot_part_index is not None:
            b_idx = item.boot_part_index
            b_part = parts_by_idx.get(b_idx)
            b_sz = b_part.size_bytes if b_part is not None else item.size_bytes
            rows.append(
                BootPartitionGuideRow(
                    part_index=b_idx,
                    role_badge="独立引导",
                    name=item.display_name,
                    target_machine=_arch_target_machine(item.arch),
                    is_bootable=True,
                    note=_build_tail_boot_note(
                        b_idx,
                        item.arch,
                        is_split_stub=False,
                        primary_idx=primary_idx_by_arch.get(item.arch),
                    ),
                    size_bytes=b_sz,
                )
            )
        elif item.part_indices:
            r_idx = item.part_indices[0]
            r_part = parts_by_idx.get(r_idx)
            r_sz = r_part.size_bytes if r_part is not None else item.size_bytes
            rows.append(
                BootPartitionGuideRow(
                    part_index=r_idx,
                    role_badge="原盘数据（勿选）",
                    name=item.display_name,
                    target_machine="原始镜像数据区",
                    is_bootable=False,
                    note="供对应引导分区自动读取或作为原始镜像存储，无需在 BIOS 手动选择",
                    size_bytes=r_sz,
                )
            )

    rows.sort(key=lambda r: r.part_index)
    return UsbBootGuide(
        disk_title=f"{info.disk.model} ({info.disk.device_path})",
        rows=rows,
        ventoy_iso_names=ventoy_names,
        vtoyefi_arm64_disabled=info.vtoyefi_arm64_disabled,
    )


def build_boot_guide_from_master_summary(summary: MasterDiskSummary) -> UsbBootGuide:
    """Build BIOS partition-number boot guide from a cloned master disk summary."""
    parts_by_idx: Dict[int, PartitionInfo] = {p.index: p for p in summary.disk.partitions}
    p1 = parts_by_idx.get(summary.ventoy_part_index)
    p2 = parts_by_idx.get(summary.vtoyefi_part_index)
    fs_label = (p1.fs_type.upper() if p1 is not None and p1.fs_type else "NTFS")
    ventoy_names = [
        f for f in summary.ventoy_files
        if not f.replace("\\", "/").upper().startswith("LINEBOOT_LOGS/")
    ]
    rows: List[BootPartitionGuideRow] = []

    p1_note = (
        f"存放 {_summarize_iso_names(ventoy_names)}；若 BIOS 列出 Partition 1 请忽略，改选 Partition 2"
        if ventoy_names
        else "暂无主区 ISO；若 BIOS 列出 Partition 1 请忽略，改选 Partition 2"
    )
    rows.append(
        BootPartitionGuideRow(
            part_index=summary.ventoy_part_index,
            role_badge="数据区（勿选）",
            name=f"Ventoy 主区 ({fs_label})",
            target_machine="纯镜像存储，无引导程序",
            is_bootable=False,
            note=p1_note,
            size_bytes=p1.size_bytes if p1 is not None else summary.ventoy_used_bytes,
        )
    )

    p2_idx = summary.vtoyefi_part_index
    p2_note = f"装 Windows / 普通 Linux / 兆芯 x86 一律选 Partition {p2_idx}"
    if summary.vtoyefi_arm64_disabled:
        p2_note += "；已隐藏 BOOTAA64.EFI 防抢华为引导"
    if any(_guess_arch_from_name(p.name) == CpuArch.LOONGARCH64 for p in summary.tail_partitions):
        p2_note += "；已写入龙芯桥接（昆仑 BIOS 仅显示单个 U 盘项时可直接进入）"
    rows.append(
        BootPartitionGuideRow(
            part_index=p2_idx,
            role_badge="x86 引导",
            name="VTOYEFI (Ventoy)",
            target_machine="普通 / 兆芯 x86_64 电脑",
            is_bootable=True,
            note=p2_note,
            size_bytes=p2.size_bytes if p2 is not None else 32 * 1024 * 1024,
        )
    )

    for p in summary.tail_partitions:
        is_esp = p.type_guid.upper() == GPT_TYPE_ESP.upper()
        arch = _guess_arch_from_name(p.name)
        if is_esp:
            is_stub = p.name.upper().endswith("-BOOT")
            rows.append(
                BootPartitionGuideRow(
                    part_index=p.index,
                    role_badge="独立引导",
                    name=f"{p.name}（引导小分区）" if is_stub else (p.name or f"Part {p.index}"),
                    target_machine=_arch_target_machine(arch),
                    is_bootable=True,
                    note=_build_tail_boot_note(p.index, arch, is_split_stub=is_stub, primary_idx=None),
                    size_bytes=p.size_bytes,
                )
            )
        else:
            rows.append(
                BootPartitionGuideRow(
                    part_index=p.index,
                    role_badge="原盘数据（勿选）",
                    name=p.name or f"Part {p.index}",
                    target_machine="ISO9660 原盘数据（由前一项引导）",
                    is_bootable=False,
                    note="供前一个引导小分区自动读取，无需在 BIOS 手动选择",
                    size_bytes=p.size_bytes,
                )
            )

    rows.sort(key=lambda r: r.part_index)
    return UsbBootGuide(
        disk_title=f"母盘复刻：{summary.disk.model} ({summary.disk.device_path})",
        rows=rows,
        ventoy_iso_names=ventoy_names,
        vtoyefi_arm64_disabled=summary.vtoyefi_arm64_disabled,
    )


def format_boot_guide_text(guide: UsbBootGuide) -> str:
    """Format boot guide as copyable plain text."""
    lines = [
        "=== LineBoot 上机引导对照与 Secure Boot 指引 ===",
    ]
    if guide.disk_title:
        lines.append(f"设备 / 方案: {guide.disk_title}")
    lines.append("")
    lines.append("[BIOS 启动菜单分区号对照]")
    for row in guide.rows:
        lines.append(
            f"  Partition {row.part_index} | [{row.role_badge}] | {row.name} | {row.target_machine} | {row.note}"
        )
    if guide.ventoy_iso_names:
        lines.append("")
        lines.append("[Ventoy 主区镜像（从 Partition 2 进入后可见）]")
        for name in guide.ventoy_iso_names:
            lines.append(f"  - {name}")
    if guide.general_tips:
        lines.append("")
        lines.append("[通用提示]")
        for tip in guide.general_tips:
            lines.append(f"  • {tip}")
    if guide.secure_boot_steps:
        lines.append("")
        lines.append("[Secure Boot（安全启动）首次进入 Partition 2 蓝屏处理指引]")
        for idx, step in enumerate(guide.secure_boot_steps, start=1):
            lines.append(f"  {idx}. {step}")
    return "\n".join(lines) + "\n"
