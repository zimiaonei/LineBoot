from __future__ import annotations

from pathlib import Path

from lineboot.core.fat32_tools import (
    inject_same_arch_chainload_entries,
    make_unique_fat32_label,
    patch_grub_cfg_for_fat32,
    sanitize_fat32_label,
    write_split_boot_stub_grub_cfg,
)
from lineboot.core.iso_inspector import GPT_TYPE_ESP, GPT_TYPE_LINUX_FS
from lineboot.core.models import CpuArch, IsoInfo, TailWriteMode, Zone
from lineboot.core.planner import (
    ALIGN_1MIB,
    BOOT_STUB_BYTES,
    FAT32_MAX_FILE,
    VTOYEFI_BYTES,
    choose_tail_write_mode,
    plan_disk_layout,
)


def _dummy_iso(
    name: str,
    arch: CpuArch,
    total_size: int,
    max_file_size: int,
    zone: Zone = Zone.TAIL,
    is_windows: bool = False,
) -> IsoInfo:
    return IsoInfo(
        path=Path(f"C:/isos/{name}"),
        filename=name,
        total_size=total_size,
        max_file_size=max_file_size,
        volume_label="Kylin-Desktop-V10-SP1-LA64",
        arch=arch,
        is_img=False,
        is_windows_iso=is_windows,
        has_efi_dir=True,
        efi_in_eltorito=False,
        efi_boot_files=(
            ["EFI/BOOT/BOOTLOONGARCH64.EFI"]
            if arch == CpuArch.LOONGARCH64
            else (["EFI/BOOT/BOOTAA64.EFI"] if arch == CpuArch.ARM64 else ["EFI/BOOT/BOOTX64.EFI"])
        ),
        grub_cfg_paths=["EFI/BOOT/grub.cfg"],
        has_casper=True,
        kernel_hint_path="/casper/vmlinuz",
        default_zone=zone,
        zone=zone,
        allow_zone_switch=not is_windows,
        img_gpt_type_guid=None,
    )


def test_fat32_exact_4gib_boundary() -> None:
    below = _dummy_iso("kylin_la_small.iso", CpuArch.LOONGARCH64, 4_500_000_000, FAT32_MAX_FILE)
    exact_over = _dummy_iso("kylin_la_big.iso", CpuArch.LOONGARCH64, 5_000_000_000, FAT32_MAX_FILE + 1)

    assert choose_tail_write_mode(below) == TailWriteMode.FAT32_EXTRACT
    assert choose_tail_write_mode(exact_over) == TailWriteMode.SPLIT_BOOT_RAW_ISO

    plan = plan_disk_layout([below, exact_over], disk_size_bytes=64 * (1024 ** 3))
    assert len(plan.tail_partitions) == 3  # 1 FAT32 + (1 Boot Stub + 1 Raw ISO)
    assert plan.tail_partitions[0].role == "tail_fat32"
    assert plan.tail_partitions[0].type_guid == GPT_TYPE_ESP
    assert plan.tail_partitions[1].role == "tail_boot_stub"
    assert plan.tail_partitions[1].size_bytes == BOOT_STUB_BYTES
    assert plan.tail_partitions[1].type_guid == GPT_TYPE_ESP
    assert plan.tail_partitions[2].role == "tail_raw_iso"
    assert plan.tail_partitions[2].type_guid == GPT_TYPE_LINUX_FS
    assert plan.tail_partitions[2].size_bytes % ALIGN_1MIB == 0
    assert plan.ventoy_efi_bytes == VTOYEFI_BYTES


def test_capacity_fit_and_shortfall() -> None:
    win = _dummy_iso("Win11.iso", CpuArch.X86_64, 6 * (1024 ** 3), 4 * (1024 ** 3), zone=Zone.VENTOY, is_windows=True)
    la = _dummy_iso("Kylin-LA64.iso", CpuArch.LOONGARCH64, 8 * (1024 ** 3), 3 * (1024 ** 3))
    arm = _dummy_iso("Kylin-ARM64.iso", CpuArch.ARM64, 5 * (1024 ** 3), 2 * (1024 ** 3))

    small_plan = plan_disk_layout([win, la, arm], disk_size_bytes=16 * (1024 ** 3))
    assert small_plan.fits_disk is False
    assert small_plan.shortfall_bytes > 0

    big_plan = plan_disk_layout([win, la, arm], disk_size_bytes=64 * (1024 ** 3))
    assert big_plan.fits_disk is True
    assert big_plan.shortfall_bytes == 0
    assert big_plan.ventoy_main_bytes > 6 * (1024 ** 3)


def test_vtoyefi_arm64_shield_logic() -> None:
    la = _dummy_iso("Kylin-LA64.iso", CpuArch.LOONGARCH64, 4 * (1024 ** 3), 2 * (1024 ** 3))
    arm = _dummy_iso("Kylin-ARM64.iso", CpuArch.ARM64, 4 * (1024 ** 3), 2 * (1024 ** 3))

    assert plan_disk_layout([la], 64 * (1024 ** 3), shield_vtoyefi_arm64=True).should_disable_vtoyefi_arm64 is False
    assert plan_disk_layout([la, arm], 64 * (1024 ** 3), shield_vtoyefi_arm64=True).should_disable_vtoyefi_arm64 is True
    assert plan_disk_layout([la, arm], 64 * (1024 ** 3), shield_vtoyefi_arm64=False).should_disable_vtoyefi_arm64 is False


def test_same_arch_groups_and_chainload_injection(tmp_path: Path) -> None:
    la1 = _dummy_iso("Kylin-LA64-V10.iso", CpuArch.LOONGARCH64, 4 * (1024 ** 3), 2 * (1024 ** 3))
    la2 = _dummy_iso("Kylin-LA64-2403.iso", CpuArch.LOONGARCH64, 5 * (1024 ** 3), 4_300_000_000)
    plan = plan_disk_layout([la1, la2], 64 * (1024 ** 3))
    assert CpuArch.LOONGARCH64 in plan.same_arch_groups
    assert len(plan.same_arch_groups[CpuArch.LOONGARCH64]) == 2

    boot_cfg = tmp_path / "EFI" / "BOOT" / "grub.cfg"
    boot_cfg.parent.mkdir(parents=True)
    boot_cfg.write_text('menuentry "Primary" { linux /casper/vmlinuz }\n', encoding="utf-8")

    inject_same_arch_chainload_entries(
        tmp_path,
        [("Kylin-LA64-2403", "KYLINLA2", "/EFI/BOOT/BOOTLOONGARCH64.EFI")],
    )
    # Re-injecting must be idempotent
    inject_same_arch_chainload_entries(
        tmp_path,
        [("Kylin-LA64-2403", "KYLINLA2", "/EFI/BOOT/BOOTLOONGARCH64.EFI")],
    )
    text = boot_cfg.read_text(encoding="utf-8")
    assert text.count("# BEGIN LINEBOOT CHAINLOAD") == 1
    assert "chainloader ($lb_peer)/EFI/BOOT/BOOTLOONGARCH64.EFI" in text
    assert 'search --no-floppy --set=lb_peer --label "KYLINLA2"' in text


def test_patch_grub_cfg_for_fat32_and_split_stub(tmp_path: Path) -> None:
    cfg = tmp_path / "EFI" / "BOOT" / "grub.cfg"
    cfg.parent.mkdir(parents=True)
    orig = "linux /casper/vmlinuz boot=casper CDLABEL=Kylin-Desktop-V10-SP1 quiet\n"
    cfg.write_text(orig, encoding="utf-8")

    assert sanitize_fat32_label("Kylin-Desktop-V10-SP1") == "KYLIN-DESKT"
    patched = patch_grub_cfg_for_fat32(tmp_path, "Kylin-Desktop-V10-SP1", "KYLIN-LA64-1")
    assert patched == [cfg]
    assert cfg.with_suffix(".cfg.orig").read_text(encoding="utf-8") == orig
    assert "CDLABEL=KYLIN-LA6-1" in cfg.read_text(encoding="utf-8")

    stub = tmp_path / "stub"
    written = write_split_boot_stub_grub_cfg(stub, "Kylin-Desktop-V10-SP1-LA64", "/casper/vmlinuz")
    assert (stub / "EFI" / "BOOT" / "grub.cfg") in written
    assert (stub / "boot" / "grub" / "grub.cfg") in written
    content = (stub / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert 'set lb_iso_root=""' in content
    assert 'search --no-floppy --set=lb_iso_root --label "Kylin-Desktop-V10-SP1-LA64"' in content
    assert 'search --no-floppy --set=lb_iso_root --file "/casper/vmlinuz"' in content
    assert 'set root="$lb_iso_root"' in content


def test_sanitize_and_unique_fat32_labels_preserve_sequence() -> None:
    l1 = sanitize_fat32_label("KYLIN-ARM64-1")
    l2 = sanitize_fat32_label("KYLIN-ARM64-2")
    assert l1 != l2
    assert len(l1) <= 11 and len(l2) <= 11
    assert l1.endswith("-1") and l2.endswith("-2")

    used = set()
    u1 = make_unique_fat32_label("麒麟", used)
    u2 = make_unique_fat32_label("麒麟", used)
    assert u1 != u2
    assert len(u1) <= 11 and len(u2) <= 11
