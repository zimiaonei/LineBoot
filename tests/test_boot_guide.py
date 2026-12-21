from __future__ import annotations

import lzma
from pathlib import Path

from lineboot.core.boot_guide import (
    build_boot_guide_from_managed_disk,
    build_boot_guide_from_master_summary,
    build_boot_guide_from_plan,
    format_boot_guide_text,
)
from lineboot.core.clone_engine import inspect_master_disk
from lineboot.core.disk_manager import IncrementalUsbManager, inspect_managed_disk
from lineboot.core.fat_reader import build_minimal_fat16_image
from lineboot.core.flash_engine import MixFlashEngine
from lineboot.core.iso_inspector import inspect_image
from lineboot.core.models import BackupDecision, TailWriteMode, TaskStatus
from lineboot.core.planner import plan_disk_layout
from lineboot.core.platform.mock import MockDiskBackend
from lineboot.core.ventoy_provider import VentoyBundle
from tests.fixtures.iso_factory import (
    make_kylin_arm64_iso,
    make_kylin_loongarch_iso,
    make_windows_x64_iso,
    make_zhaoxin_linux_x64_iso,
)


def _make_mock_bundle(tmp_path: Path) -> VentoyBundle:
    vdir = tmp_path / "ventoy_bundle"
    (vdir / "boot").mkdir(parents=True, exist_ok=True)
    (vdir / "ventoy").mkdir(parents=True, exist_ok=True)
    boot = vdir / "boot" / "boot.img"
    core = vdir / "boot" / "core.img.xz"
    disk = vdir / "ventoy" / "ventoy.disk.img.xz"
    boot.write_bytes(b"\x00" * 512)
    core.write_bytes(lzma.compress(b"CORE"))
    vtoy_fat = build_minimal_fat16_image(
        {
            "EFI/BOOT/BOOTX64.EFI": b"MZ-X64",
            "EFI/BOOT/BOOTAA64.EFI": b"MZ-ARM64",
        },
        volume_label="VTOYEFI",
    )
    disk.write_bytes(lzma.compress(vtoy_fat))
    return VentoyBundle(vdir, "1.1.19", False, True, boot, core, disk)


def test_build_boot_guide_from_plan_mixed_arches_and_split_iso(tmp_path: Path) -> None:
    win = inspect_image(make_windows_x64_iso(tmp_path / "Win11_24H2_x64.iso"))
    zx = inspect_image(make_zhaoxin_linux_x64_iso(tmp_path / "Kylin-Zhaoxin-x86_64.iso"))
    la1 = inspect_image(
        make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-V10.iso", volume_id="Kylin-LA64-V10")
    )
    arm = inspect_image(
        make_kylin_arm64_iso(tmp_path / "Kylin-ARM64-Big.iso", volume_id="Kylin-ARM64-BIG")
    )
    la2 = inspect_image(
        make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-2403.iso", volume_id="Kylin-LA64-2403")
    )

    plan = plan_disk_layout(
        [win, zx, la1, arm, la2],
        disk_size_bytes=64 * (1024 ** 3),
        shield_vtoyefi_arm64=True,
        mode_overrides={str(arm.path): TailWriteMode.SPLIT_BOOT_RAW_ISO},
    )
    guide = build_boot_guide_from_plan(plan, disk_title="混合测试盘")

    assert [r.part_index for r in guide.rows] == [1, 2, 3, 4, 5, 6]
    assert [r.is_bootable for r in guide.rows] == [False, True, True, True, False, True]
    assert guide.vtoyefi_arm64_disabled is True
    assert "BOOTAA64.EFI" in guide.rows[1].note
    assert "龙芯桥接" in guide.rows[1].note
    assert "昆仑 BIOS" in guide.rows[1].note
    assert "Partition 3" in guide.rows[5].note
    assert "切换" in guide.rows[5].note
    assert "Win11_24H2_x64.iso" in guide.ventoy_iso_names
    assert "Kylin-Zhaoxin-x86_64.iso" in guide.ventoy_iso_names

    sb_joined = "\n".join(guide.secure_boot_steps)
    assert "0x1A" in sb_joined
    assert "Perform MOK management" in sb_joined
    assert "ENROLL_THIS_KEY_IN_MOKMANAGER.cer" in sb_joined
    assert "Secure Boot" in sb_joined


def test_build_boot_guide_from_managed_disk_non_contiguous_slots(tmp_path: Path) -> None:
    backend = MockDiskBackend(tmp_path / "ws")
    backend.add_virtual_usb("usb1", "Kingston 64G", 64 * (1024 ** 3))
    bundle = _make_mock_bundle(tmp_path)

    win = inspect_image(make_windows_x64_iso(tmp_path / "Win11.iso"))
    la1 = inspect_image(
        make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-1.iso", volume_id="Kylin-LA64-1")
    )
    res = MixFlashEngine(backend, bundle).run(
        disk_ids=["usb1"],
        images=[win, la1],
        backup_decision=BackupDecision(mode="none"),
    )
    assert res["usb1"].status == TaskStatus.DONE

    mgr = IncrementalUsbManager(backend)
    la2 = inspect_image(
        make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-2.iso", volume_id="Kylin-LA64-2")
    )
    assert mgr.add_images("usb1", [la2]).status == TaskStatus.DONE

    # Delete original Partition 3 so remaining GPT slots are non-contiguous: [1, 2, 4]
    info_before = inspect_managed_disk(backend, "usb1")
    first_tail = sorted(info_before.tail_items, key=lambda it: it.part_indices[0])[0]
    assert first_tail.part_indices == [3]
    assert mgr.delete_tail_item("usb1", first_tail.item_id).status == TaskStatus.DONE

    info_after = inspect_managed_disk(backend, "usb1")
    real_indices = sorted(p.index for p in info_after.disk.partitions)
    assert real_indices == [1, 2, 4]

    guide = build_boot_guide_from_managed_disk(info_after)
    assert [r.part_index for r in guide.rows] == real_indices
    assert guide.rows[0].is_bootable is False
    assert guide.rows[1].is_bootable is True
    assert "龙芯桥接" in guide.rows[1].note
    assert "昆仑 BIOS" in guide.rows[1].note
    assert guide.rows[2].is_bootable is True
    assert "Partition 4" in guide.rows[2].note


def test_build_boot_guide_from_master_summary_and_text_format(tmp_path: Path) -> None:
    backend = MockDiskBackend(tmp_path / "ws_clone")
    backend.add_virtual_usb("master", "Master 64G", 64 * (1024 ** 3))
    bundle = _make_mock_bundle(tmp_path)

    win = inspect_image(make_windows_x64_iso(tmp_path / "Win11_x64.iso"))
    arm = inspect_image(make_kylin_arm64_iso(tmp_path / "Kylin-ARM64.iso"))
    res = MixFlashEngine(backend, bundle).run(
        disk_ids=["master"],
        images=[win, arm],
        backup_decision=BackupDecision(mode="none"),
    )
    assert res["master"].status == TaskStatus.DONE

    summary = inspect_master_disk(backend, "master")
    guide = build_boot_guide_from_master_summary(summary)
    assert [r.part_index for r in guide.rows] == [1, 2, 3]
    assert guide.vtoyefi_arm64_disabled is True

    text = format_boot_guide_text(guide)
    assert "Partition 2" in text
    assert "VTOYEFI" in text
    assert "ENROLL_THIS_KEY_IN_MOKMANAGER.cer" in text
    assert "Partition 3" in text
