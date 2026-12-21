from __future__ import annotations

import lzma
from pathlib import Path

import pytest

from lineboot.core.clone_engine import MasterCloneEngine, inspect_master_disk
from lineboot.core.disk_manager import (
    IncrementalUsbManager,
    inspect_managed_disk,
    plan_incremental_addition,
)
from lineboot.core.fat_reader import build_minimal_fat16_image
from lineboot.core.flash_engine import MixFlashEngine
from lineboot.core.iso_inspector import inspect_image
from lineboot.core.models import BackupDecision, CpuArch, TailWriteMode, TaskStatus
from lineboot.core.platform.base import DiskOperationError
from lineboot.core.platform.mock import MockDiskBackend
from lineboot.core.ventoy_provider import VentoyBundle
from tests.fixtures.iso_factory import (
    make_kylin_arm64_iso,
    make_kylin_loongarch_iso,
    make_windows_x64_iso,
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
    return VentoyBundle(vdir, "1.0.99", False, True, boot, core, disk)


def _seed_flashed_ntfs_usb(tmp_path: Path):
    gb = 1024 ** 3
    backend = MockDiskBackend(tmp_path / "ws")
    backend.add_virtual_usb("usb1", "SanDisk NTFS 64G", 64 * gb)
    bundle = _make_mock_bundle(tmp_path)
    win_info = inspect_image(make_windows_x64_iso(tmp_path / "Win11_x64.iso"))
    la1_info = inspect_image(
        make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-V10.iso", volume_id="Kylin-LA64-V10")
    )
    res = MixFlashEngine(backend, bundle).run(
        disk_ids=["usb1"],
        images=[win_info, la1_info],
        backup_decision=BackupDecision(mode="none"),
    )
    assert res["usb1"].status == TaskStatus.DONE
    return backend, bundle, win_info, la1_info


def test_ntfs_shrink_add_tail_split_delete_reuse_reclaim_and_clone(tmp_path: Path) -> None:
    backend, bundle, win_info, la1_info = _seed_flashed_ntfs_usb(tmp_path)
    mgr = IncrementalUsbManager(backend)

    # 1. Inspect initial NTFS USB
    info0 = inspect_managed_disk(backend, "usb1")
    assert info0.ventoy_fs == "NTFS"
    assert info0.can_shrink_main is True
    assert info0.vtoyefi_arm64_disabled is False
    assert len(info0.tail_items) == 1
    assert info0.tail_items[0].arch == CpuArch.LOONGARCH64

    p1_orig = backend.get_disk_info("usb1").partitions[0]
    p2_orig = backend.get_disk_info("usb1").partitions[1]
    assert p2_orig.start_lba == p1_orig.start_lba + p1_orig.sector_count

    # 2. Add second LoongArch64 image -> triggers NTFS shrink + VTOYEFI slide left + chainload injection
    la2_info = inspect_image(
        make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-2403.iso", volume_id="Kylin-LA64-2403")
    )
    plan_la2 = plan_incremental_addition(info0, la2_info)
    assert plan_la2.strategy == "shrink_ntfs"
    assert plan_la2.shrink_bytes > 0

    add_res = mgr.add_images("usb1", [la2_info])
    assert add_res.status == TaskStatus.DONE

    disk_after_la2 = backend.get_disk_info("usb1")
    parts_after_la2 = {p.index: p for p in disk_after_la2.partitions}
    assert parts_after_la2[1].size_bytes < p1_orig.size_bytes
    assert parts_after_la2[2].start_lba == parts_after_la2[1].start_lba + parts_after_la2[1].sector_count

    # Ventoy ISO remains untouched
    v_mnt = backend.mount_partition("usb1", 1)
    assert (v_mnt / "Win11_x64.iso").read_bytes() == win_info.path.read_bytes()
    backend.unmount_partition("usb1", 1, v_mnt)

    # First LA64 ESP (physically earliest: orig Part 3) gets chainload menuentry for the new LA64 ESP
    info1 = inspect_managed_disk(backend, "usb1")
    assert len(info1.tail_items) == 2
    la_sorted = sorted(info1.tail_items, key=lambda it: it.start_lba)
    first_la = la_sorted[0]
    assert first_la.boot_part_index is not None
    la_mnt = backend.mount_partition("usb1", first_la.boot_part_index)
    grub_txt = (la_mnt / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert "[LineBoot] Switch to:" in grub_txt
    assert "BOOTLOONGARCH64.EFI" in grub_txt
    backend.unmount_partition("usb1", first_la.boot_part_index, la_mnt)

    # 3. Add a SPLIT_BOOT_RAW_ISO ARM64 image via NTFS shrink -> VTOYEFI BOOTAA64.EFI auto-disabled
    arm_info = inspect_image(
        make_kylin_arm64_iso(tmp_path / "Kylin-ARM64-Big.iso", volume_id="Kylin-ARM64-BIG")
    )
    overrides = {str(arm_info.path): TailWriteMode.SPLIT_BOOT_RAW_ISO}
    add_arm = mgr.add_images("usb1", [arm_info], mode_overrides=overrides, shield_vtoyefi_arm64=True)
    assert add_arm.status == TaskStatus.DONE
    assert backend.get_vtoyefi_arm64_disabled("usb1") is True

    info2 = inspect_managed_disk(backend, "usb1")
    arm_items = [it for it in info2.tail_items if it.arch == CpuArch.ARM64]
    assert len(arm_items) == 1
    assert arm_items[0].write_mode == TailWriteMode.SPLIT_BOOT_RAW_ISO
    assert len(arm_items[0].part_indices) == 2

    # 4. Delete the SPLIT_BOOT_RAW_ISO ARM64 pair -> both partitions removed & VTOYEFI BOOTAA64.EFI restored
    arm_size_before = arm_items[0].size_bytes
    del_arm = mgr.delete_tail_item("usb1", arm_items[0].item_id, shield_vtoyefi_arm64=True)
    assert del_arm.status == TaskStatus.DONE
    assert backend.get_vtoyefi_arm64_disabled("usb1") is False

    info3 = inspect_managed_disk(backend, "usb1")
    assert all(it.arch != CpuArch.ARM64 for it in info3.tail_items)
    assert info3.adjacent_gap_bytes >= arm_size_before

    # 5. Reuse existing free gap (NO NTFS shrink!) when adding a same-sized SPLIT_BOOT_RAW_ISO image
    p1_before_reuse = info3.ventoy_size_bytes
    p2_before_reuse = info3.vtoyefi_part.start_lba
    arm_reuse = inspect_image(
        make_kylin_arm64_iso(tmp_path / "Kylin-ARM64-Fit.iso", volume_id="Kylin-ARM64-FIT")
    )
    reuse_overrides = {str(arm_reuse.path): TailWriteMode.SPLIT_BOOT_RAW_ISO}
    plan_reuse = plan_incremental_addition(info3, arm_reuse, forced_mode=TailWriteMode.SPLIT_BOOT_RAW_ISO)
    assert plan_reuse.strategy == "reuse_gap"
    assert plan_reuse.shrink_bytes == 0
    assert mgr.add_images("usb1", [arm_reuse], mode_overrides=reuse_overrides).status == TaskStatus.DONE
    info4 = inspect_managed_disk(backend, "usb1")
    assert info4.ventoy_size_bytes == p1_before_reuse
    assert info4.vtoyefi_part.start_lba == p2_before_reuse
    assert backend.get_vtoyefi_arm64_disabled("usb1") is True

    # 6. Delete arm_reuse -> reclaim adjacent gap expands NTFS back and slides VTOYEFI right
    arm_reuse_item = [it for it in info4.tail_items if it.arch == CpuArch.ARM64][0]
    assert mgr.delete_tail_item("usb1", arm_reuse_item.item_id).status == TaskStatus.DONE
    assert backend.get_vtoyefi_arm64_disabled("usb1") is False
    info5 = inspect_managed_disk(backend, "usb1")
    assert info5.adjacent_gap_bytes > 0
    reclaim_res = mgr.reclaim_adjacent_gap("usb1")
    assert reclaim_res.status == TaskStatus.DONE
    info6 = inspect_managed_disk(backend, "usb1")
    assert info6.ventoy_size_bytes > p1_before_reuse
    assert info6.adjacent_gap_bytes == 0

    # Verify Ventoy file survived shrink, gap reuse, delete, and expand
    v_mnt2 = backend.mount_partition("usb1", 1)
    assert (v_mnt2 / "Win11_x64.iso").read_bytes() == win_info.path.read_bytes()
    backend.unmount_partition("usb1", 1, v_mnt2)

    # 7. Delete second LA64 peer -> stale chainload block stripped from remaining primary LA64 ESP
    la_now = sorted(info6.tail_items, key=lambda it: it.start_lba)
    assert len(la_now) == 2
    assert mgr.delete_tail_item("usb1", la_now[1].item_id).status == TaskStatus.DONE
    info7 = inspect_managed_disk(backend, "usb1")
    la_last = [it for it in info7.tail_items if it.arch == CpuArch.LOONGARCH64][0]
    assert la_last.boot_part_index is not None
    la_last_mnt = backend.mount_partition("usb1", la_last.boot_part_index)
    last_grub = (la_last_mnt / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert "BEGIN LINEBOOT CHAINLOAD" not in last_grub
    backend.unmount_partition("usb1", la_last.boot_part_index, la_last_mnt)

    # 8. Master clone cleanly clones the incrementally-modified disk (including VTOYEFI LA64 bridge)
    backend.add_virtual_usb("clone_dst", "Clone 64G", 64 * (1024 ** 3))
    summary = inspect_master_disk(backend, "usb1")
    assert len(summary.tail_partitions) >= 1
    clone_res = MasterCloneEngine(backend, bundle).run(
        master_disk_id="usb1",
        target_disk_ids=["clone_dst"],
        backup_decision=BackupDecision(mode="none"),
    )
    assert clone_res["clone_dst"].status == TaskStatus.DONE
    clone_p2 = backend.mount_partition("clone_dst", 2)
    assert (clone_p2 / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").exists()
    assert (clone_p2 / "EFI" / "BOOT" / "grub.cfg").exists()
    assert (clone_p2 / "boot" / "grub" / "grub.cfg").exists()
    backend.unmount_partition("clone_dst", 2, clone_p2)

    # 9. Deleting ALL LoongArch64 tail items removes VTOYEFI bridge; re-adding restores it
    assert mgr.delete_tail_item("usb1", la_last.item_id).status == TaskStatus.DONE
    p2_cleared = backend.mount_partition("usb1", 2)
    assert not (p2_cleared / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").exists()
    assert not (p2_cleared / "EFI" / "BOOT" / "BOOTLOONGARCH.EFI").exists()
    assert not (p2_cleared / "EFI" / "BOOT" / "grub.cfg").exists()
    assert not (p2_cleared / "boot" / "grub" / "grub.cfg").exists()
    assert (p2_cleared / "EFI" / "BOOT" / "BOOTX64.EFI").exists()
    backend.unmount_partition("usb1", 2, p2_cleared)

    la_readd = inspect_image(
        make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-Readd.iso", volume_id="Kylin-LA64-RE")
    )
    assert mgr.add_images("usb1", [la_readd]).status == TaskStatus.DONE
    p2_rebuilt = backend.mount_partition("usb1", 2)
    assert (p2_rebuilt / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").exists()
    assert (p2_rebuilt / "EFI" / "BOOT" / "grub.cfg").exists()
    assert "KYLIN-LA64" in (p2_rebuilt / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    backend.unmount_partition("usb1", 2, p2_rebuilt)


def test_partial_shrink_combines_adjacent_gap(tmp_path: Path) -> None:
    backend, _bundle, _win, la1_info = _seed_flashed_ntfs_usb(tmp_path)
    mgr = IncrementalUsbManager(backend)

    # Delete original la1 (FAT32 ~129 MiB) to leave an adjacent gap smaller than a 200 MiB ISO
    info0 = inspect_managed_disk(backend, "usb1")
    first_item = info0.tail_items[0]
    assert mgr.delete_tail_item("usb1", first_item.item_id).status == TaskStatus.DONE
    info1 = inspect_managed_disk(backend, "usb1")
    assert info1.adjacent_gap_bytes > 0

    # Force a larger image (total_size > adjacent_gap_bytes) using a cloned IsoInfo with larger total_size
    arm_big = inspect_image(make_kylin_arm64_iso(tmp_path / "ARM-Big.iso", volume_id="ARM-BIG"))
    arm_big.total_size = info1.adjacent_gap_bytes + 64 * 1024 * 1024
    plan = plan_incremental_addition(info1, arm_big, forced_mode=TailWriteMode.SPLIT_BOOT_RAW_ISO)
    assert plan.strategy == "shrink_ntfs"
    assert 0 < plan.shrink_bytes < plan.required_bytes
    assert mgr.add_images("usb1", [arm_big], mode_overrides={str(arm_big.path): TailWriteMode.SPLIT_BOOT_RAW_ISO}).status == TaskStatus.DONE
    # Confirm VTOYEFI remains contiguous after partial shrink
    disk_after = backend.get_disk_info("usb1")
    p_map = {p.index: p for p in disk_after.partitions}
    assert p_map[2].start_lba == p_map[1].start_lba + p_map[1].sector_count


def test_ventoy_copy_delete_and_path_traversal_guard(tmp_path: Path) -> None:
    backend, _bundle, _win, _la1 = _seed_flashed_ntfs_usb(tmp_path)
    mgr = IncrementalUsbManager(backend)

    win2 = inspect_image(make_windows_x64_iso(tmp_path / "Win10_x64.iso"))
    p1_before = backend.get_disk_info("usb1").partitions[0].size_bytes
    assert mgr.add_images("usb1", [win2]).status == TaskStatus.DONE
    assert backend.get_disk_info("usb1").partitions[0].size_bytes == p1_before

    info = inspect_managed_disk(backend, "usb1")
    assert any(f.filename == "Win10_x64.iso" for f in info.ventoy_files)

    assert mgr.delete_ventoy_file("usb1", "Win10_x64.iso").status == TaskStatus.DONE
    info_after = inspect_managed_disk(backend, "usb1")
    assert all(f.filename != "Win10_x64.iso" for f in info_after.ventoy_files)

    bad = mgr.delete_ventoy_file("usb1", "../outside.txt")
    assert bad.status == TaskStatus.FAILED


def test_legacy_exfat_and_ntfs_floor_and_protected_slots(tmp_path: Path) -> None:
    backend, _bundle, _win, la1_info = _seed_flashed_ntfs_usb(tmp_path)
    mgr = IncrementalUsbManager(backend)

    # Protected slots 1 and 2 cannot be deleted
    with pytest.raises(DiskOperationError):
        backend.delete_gpt_partition("usb1", 1)
    with pytest.raises(DiskOperationError):
        backend.delete_gpt_partition("usb1", 2)

    # Insufficient shrinkable NTFS floor fails cleanly without altering partitions
    p1_size = backend.get_disk_info("usb1").partitions[0].size_bytes
    backend.set_mock_ntfs_min_floor("usb1", p1_size)
    la_new = inspect_image(make_kylin_loongarch_iso(tmp_path / "LA-NoRoom.iso", volume_id="LA-NOROOM"))
    fail_floor = mgr.add_images("usb1", [la_new])
    assert fail_floor.status == TaskStatus.FAILED
    assert backend.get_disk_info("usb1").partitions[0].size_bytes == p1_size

    # Legacy exFAT disk refuses NTFS shrink but allows Ventoy copy & tail delete & gap reuse
    backend.set_mock_part_fs("usb1", 1, "exFAT")
    info_ex = inspect_managed_disk(backend, "usb1")
    assert info_ex.can_shrink_main is False
    plan_ex = plan_incremental_addition(info_ex, la_new)
    assert plan_ex.strategy == "insufficient"
    assert "exfat" in plan_ex.reason.lower()

    win2 = inspect_image(make_windows_x64_iso(tmp_path / "Win10_Exfat.iso"))
    assert mgr.add_images("usb1", [win2]).status == TaskStatus.DONE

    # Delete existing tail item -> reuse gap still works on exFAT!
    assert mgr.delete_tail_item("usb1", info_ex.tail_items[0].item_id).status == TaskStatus.DONE
    info_ex_gap = inspect_managed_disk(backend, "usb1")
    assert plan_incremental_addition(info_ex_gap, la_new).strategy == "reuse_gap"
    assert mgr.add_images("usb1", [la_new]).status == TaskStatus.DONE
