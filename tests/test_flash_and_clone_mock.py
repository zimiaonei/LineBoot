from __future__ import annotations

import lzma
from pathlib import Path

from lineboot.core import backup_manager
from lineboot.core.clone_engine import MasterCloneEngine, inspect_master_disk
from lineboot.core.fat_reader import build_minimal_fat16_image
from lineboot.core.flash_engine import MixFlashEngine
from lineboot.core.iso_inspector import inspect_image
from lineboot.core.models import BackupDecision, TailWriteMode, TaskStatus
from lineboot.core.platform.mock import MockDiskBackend
from lineboot.core.ventoy_provider import VentoyBundle
from tests.fixtures.iso_factory import (
    make_kylin_arm64_iso,
    make_kylin_loongarch_iso,
    make_windows_x64_iso,
)


def _make_mock_bundle(tmp_path: Path) -> VentoyBundle:
    vdir = tmp_path / "ventoy_bundle"
    (vdir / "boot").mkdir(parents=True)
    (vdir / "ventoy").mkdir(parents=True)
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


def test_end_to_end_mix_flash_and_adaptive_master_clone(tmp_path: Path) -> None:
    gb = 1024 ** 3
    backend = MockDiskBackend(tmp_path / "mock_ws")
    backend.add_virtual_usb(
        "usb1",
        "SanDisk Ultra 64G",
        64 * gb,
        initial_files={"work/report.txt": b"important data" * 100},
    )
    backend.add_virtual_usb("usb2", "Kingston DT 128G", 128 * gb)
    backend.add_local_volume(tmp_path / "backup_d", "fixed-d", "DATA", 500 * gb, 200 * gb)

    win_info = inspect_image(make_windows_x64_iso(tmp_path / "Win11_x64.iso"))
    la1_info = inspect_image(make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-V10.iso", volume_id="Kylin-LA64-V10-SP1"))
    la2_info = inspect_image(make_kylin_loongarch_iso(tmp_path / "Kylin-LA64-2403.iso", volume_id="Kylin-LA64-2403"))
    arm_info = inspect_image(make_kylin_arm64_iso(tmp_path / "Kylin-ARM64.iso", volume_id="Kylin-ARM64-V10"))

    # Force la2 into SPLIT_BOOT_RAW_ISO to verify both FAT32 and >4GB Split+Raw paths end-to-end
    overrides = {str(la2_info.path): TailWriteMode.SPLIT_BOOT_RAW_ISO}
    bundle = _make_mock_bundle(tmp_path)
    backup_dest = tmp_path / "backup_d" / "LineBoot_Backup_TEST"
    engine = MixFlashEngine(backend, bundle, max_workers=2)
    results = engine.run(
        disk_ids=["usb1", "usb2"],
        images=[win_info, la1_info, la2_info, arm_info],
        backup_decision=BackupDecision(mode="auto", dest_folder=backup_dest),
        shield_vtoyefi_arm64=True,
        mode_overrides=overrides,
    )

    assert results["usb1"].status == TaskStatus.DONE
    assert results["usb2"].status == TaskStatus.DONE
    assert results["usb1"].backup_receipt is not None
    assert results["usb1"].backup_receipt.verified is True
    assert results["usb1"].backup_receipt.files_copied == 1
    assert any(backup_dest.rglob("report.txt"))

    # Check both USBs have ARM64 VTOYEFI disabled
    assert backend.get_vtoyefi_arm64_disabled("usb1") is True
    assert backend.get_vtoyefi_arm64_disabled("usb2") is True

    # Check same-arch chainload entry injected into usb1 Part 3 (first LA64 ESP)
    usb1_p3_dir = backend.mount_partition("usb1", 3)
    grub_txt = (usb1_p3_dir / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert "[LineBoot] 切换到:" in grub_txt
    assert "BOOTLOONGARCH64.EFI" in grub_txt
    backend.unmount_partition("usb1", 3, usb1_p3_dir)

    # Check Split Boot Stub (Part 4) and Raw ISO (Part 5)
    usb1_p4_dir = backend.mount_partition("usb1", 4)
    assert (usb1_p4_dir / "EFI" / "BOOT" / "grub.cfg").exists()
    assert (usb1_p4_dir / "boot" / "grub" / "grub.cfg").exists()
    stub_txt = (usb1_p4_dir / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert 'search --no-floppy --set=root --label "Kylin-LA64-2403"' in stub_txt
    backend.unmount_partition("usb1", 4, usb1_p4_dir)

    with backend.open_partition_raw_reader("usb1", 5) as reader:
        assert reader.read() == la2_info.path.read_bytes()

    # Check Ventoy Partition 1 contains Win11 ISO
    usb1_v = backend.mount_partition("usb1", 1)
    assert (usb1_v / "Win11_x64.iso").read_bytes() == win_info.path.read_bytes()
    backend.unmount_partition("usb1", 1, usb1_v)

    # Now adaptively clone 128 GB master (usb2) to TWO smaller 64 GB targets!
    backend.add_virtual_usb("clone1", "Lexar 64G", 64 * gb)
    backend.add_virtual_usb("clone2", "Netac 64G", 64 * gb)

    summary = inspect_master_disk(backend, "usb2")
    assert len(summary.tail_partitions) == 4  # LA1 FAT32 + LA2 Boot + LA2 Raw ISO + ARM64 FAT32
    assert summary.vtoyefi_arm64_disabled is True
    assert "Win11_x64.iso" in summary.ventoy_files
    assert "LINEBOOT_LOGS/.lineboot_usb" in summary.ventoy_files

    cloner = MasterCloneEngine(backend, bundle, max_workers=2)
    clone_res = cloner.run(
        master_disk_id="usb2",
        target_disk_ids=["clone1", "clone2"],
        backup_decision=BackupDecision(mode="none"),
    )
    assert clone_res["clone1"].status == TaskStatus.DONE
    assert clone_res["clone2"].status == TaskStatus.DONE

    for cid in ("clone1", "clone2"):
        assert backend.get_vtoyefi_arm64_disabled(cid) is True
        with backend.open_partition_raw_reader(cid, 5) as c_reader:
            assert c_reader.read() == la2_info.path.read_bytes()
        cv = backend.mount_partition(cid, 1)
        assert (cv / "Win11_x64.iso").read_bytes() == win_info.path.read_bytes()
        backend.unmount_partition(cid, 1, cv)


def test_backup_failure_aborts_wipe_leaving_usb_untouched(tmp_path: Path, monkeypatch) -> None:
    gb = 1024 ** 3
    backend = MockDiskBackend(tmp_path / "mock_ws2")
    backend.add_virtual_usb("usb_safe", "Protected USB", 64 * gb, initial_files={"keep.txt": b"never delete"})
    win_info = inspect_image(make_windows_x64_iso(tmp_path / "Win11.iso"))
    bundle = _make_mock_bundle(tmp_path)

    def boom(*_args, **_kwargs):
        raise backup_manager.BackupVerificationError("模拟备份校验失败")

    monkeypatch.setattr("lineboot.core.flash_engine.execute_verified_backup", boom)

    engine = MixFlashEngine(backend, bundle)
    res = engine.run(
        disk_ids=["usb_safe"],
        images=[win_info],
        backup_decision=BackupDecision(mode="auto", dest_folder=tmp_path / "bak"),
    )
    assert res["usb_safe"].status == TaskStatus.FAILED
    assert "中止擦盘" in res["usb_safe"].message

    # Original file MUST remain intact!
    mp = backend.mount_partition("usb_safe", 1)
    assert (mp / "keep.txt").read_bytes() == b"never delete"
