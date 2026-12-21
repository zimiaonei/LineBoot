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
    assert "[LineBoot] Switch to:" in grub_txt
    assert "BOOTLOONGARCH64.EFI" in grub_txt
    # Dual LoongArch64 filename mirror must exist and match byte-for-byte
    la_primary = (usb1_p3_dir / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").read_bytes()
    la_legacy = (usb1_p3_dir / "EFI" / "BOOT" / "BOOTLOONGARCH.EFI").read_bytes()
    assert la_primary == la_legacy
    backend.unmount_partition("usb1", 3, usb1_p3_dir)

    # Check VTOYEFI (Part 2) LoongArch64 bridge without touching BOOTX64.EFI
    usb1_p2_dir = backend.mount_partition("usb1", 2)
    assert (usb1_p2_dir / "EFI" / "BOOT" / "BOOTX64.EFI").read_bytes() == b"MZ-X64"
    assert (usb1_p2_dir / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").read_bytes() == la_primary
    assert (usb1_p2_dir / "EFI" / "BOOT" / "BOOTLOONGARCH.EFI").read_bytes() == la_primary
    bridge_txt = (usb1_p2_dir / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert "set lb_tail=" in bridge_txt
    assert ".lb_marker_" in bridge_txt
    backend.unmount_partition("usb1", 2, usb1_p2_dir)

    # Check Split Boot Stub (Part 4) and Raw ISO (Part 5)
    usb1_p4_dir = backend.mount_partition("usb1", 4)
    assert (usb1_p4_dir / "EFI" / "BOOT" / "grub.cfg").exists()
    assert (usb1_p4_dir / "boot" / "grub" / "grub.cfg").exists()
    stub_txt = (usb1_p4_dir / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert 'search --no-floppy --set=lb_iso_root --label "Kylin-LA64-2403"' in stub_txt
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


def test_eltorito_extracted_even_when_efi_boot_dir_exists(tmp_path: Path) -> None:
    import io
    import pycdlib
    from lineboot.core.fat_reader import build_minimal_fat16_image
    from lineboot.core.flash_engine import _ensure_arch_efi_boot_files
    from lineboot.core.models import CpuArch

    iso_path = tmp_path / "et_with_grub_cfg.iso"
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09", vol_ident="LA64_ET_TEST")
    iso.add_directory("/EFI", rr_name="EFI")
    iso.add_directory("/EFI/BOOT", rr_name="BOOT")
    cfg_bytes = b'menuentry "Test" { linux /vmlinuz }\n'
    iso.add_fp(io.BytesIO(cfg_bytes), len(cfg_bytes), iso_path="/EFI/BOOT/GRUB.CFG;1", rr_name="grub.cfg")
    fat_blob = build_minimal_fat16_image(
        {"EFI/BOOT/BOOTLOONGARCH64.EFI": b"MZ" + b"ET-ORIG" * 16},
        volume_label="EFIBOOT",
    )
    iso.add_directory("/BOOT", rr_name="boot")
    iso.add_fp(io.BytesIO(fat_blob), len(fat_blob), iso_path="/BOOT/EFIBOOT.IMG;1", rr_name="efiboot.img")
    iso.add_eltorito(
        "/BOOT/EFIBOOT.IMG;1",
        bootcatfile="/BOOT/BOOT.CAT;1",
        rr_bootcatname="boot.cat",
        efi=True,
        media_name="noemul",
        boot_load_size=0,
    )
    iso.write(str(iso_path))
    iso.close()

    info = inspect_image(iso_path)
    mnt = tmp_path / "mnt"
    (mnt / "EFI" / "BOOT").mkdir(parents=True)
    (mnt / "EFI" / "BOOT" / "grub.cfg").write_bytes(cfg_bytes)
    primary = _ensure_arch_efi_boot_files(mnt, info, CpuArch.LOONGARCH64)
    assert primary is not None and primary.exists()
    assert b"ET-ORIG" in (mnt / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").read_bytes()
    assert b"ET-ORIG" in (mnt / "EFI" / "BOOT" / "BOOTLOONGARCH.EFI").read_bytes()


def _seed_vtoyefi_tree(vtoy_root: Path) -> None:
    files = {
        "EFI/BOOT/BOOTX64.EFI": b"X64",
        "EFI/BOOT/BOOTAA64.EFI": b"AA64",
        "EFI/BOOT/BOOTMIPS.EFI": b"M" * 4096,
        "ventoy/ventoy_mips64.cpio": b"m" * 2048,
        "grub/mips64el-efi/normal.mod": b"n" * 1024,
        "EFI/BOOT/BOOTIA32.EFI": b"I" * 4096,
        "EFI/BOOT/grubia32.efi": b"i" * 1024,
        "EFI/BOOT/grubia32_real.efi": b"r" * 1024,
        "EFI/BOOT/mmia32.efi": b"s" * 1024,
        "ventoy/ventoy_ia32.efi": b"v" * 512,
        "ventoy/iso9660_ia32.efi": b"c" * 512,
        "ventoy/udf_ia32.efi": b"u" * 512,
        "ventoy/vtoyutil_ia32.efi": b"t" * 512,
        "ventoy/wimboot.i386.efi.xz": b"w" * 512,
        "tool/mount.exfat-fuse_i386": b"e" * 512,
        "grub/i386-efi/normal.mod": b"g" * 1024,
        "grub/x86_64-efi/normal.mod": b"x64mod",
        "grub/i386-pc/normal.mod": b"pcmod",
    }
    for rel, blob in files.items():
        p = vtoy_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(blob)


def test_vtoyefi_bridge_small_efi_preserves_mips_and_ia32(tmp_path: Path, monkeypatch) -> None:
    import shutil
    from collections import namedtuple

    usage_cls = namedtuple("usage", ["total", "used", "free"])
    backend = MockDiskBackend(tmp_path / "ws")
    backend.add_virtual_usb("usb_s", "Small LA64", 32 * (1024 ** 3))
    bundle = _make_mock_bundle(tmp_path)
    backend.install_ventoy_gpt("usb_s", reserve_mb=512, bundle=bundle)
    la_part = backend.create_gpt_partition(
        "usb_s", 128 * 1024 * 1024, "C12A7328-F81F-11D2-BA4B-00A0C93EC93B", "LA64"
    )
    backend.format_fat32("usb_s", la_part.index, "LA64")
    p3 = backend.mount_partition("usb_s", la_part.index)
    (p3 / "EFI" / "BOOT").mkdir(parents=True, exist_ok=True)
    (p3 / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").write_bytes(b"SMALL-LA64")
    (p3 / "EFI" / "BOOT" / ".lb_marker_LA64").write_text("LA64\n", encoding="utf-8")
    backend.unmount_partition("usb_s", la_part.index, p3)

    vtoy = backend.mount_partition("usb_s", 2)
    _seed_vtoyefi_tree(vtoy)
    backend.unmount_partition("usb_s", 2, vtoy)

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: usage_cls(32 * 1024 * 1024, 27 * 1024 * 1024, 5 * 1024 * 1024))
    engine = MixFlashEngine(backend, bundle)
    engine._install_vtoyefi_loongarch_bridge("usb_s", la_part.index, "1234-5678", None)

    vtoy_after = backend.mount_partition("usb_s", 2)
    assert (vtoy_after / "EFI" / "BOOT" / "BOOTMIPS.EFI").exists()
    assert (vtoy_after / "EFI" / "BOOT" / "BOOTIA32.EFI").exists()
    assert (vtoy_after / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").read_bytes() == b"SMALL-LA64"
    assert (vtoy_after / "EFI" / "BOOT" / "BOOTLOONGARCH.EFI").read_bytes() == b"SMALL-LA64"
    cfg_txt = (vtoy_after / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert ".lb_marker_LA64" in cfg_txt
    assert "1234-5678" in cfg_txt
    backend.unmount_partition("usb_s", 2, vtoy_after)


def test_vtoyefi_bridge_reclaims_mips_and_ia32_for_large_kylin_shim_and_grub(tmp_path: Path, monkeypatch) -> None:
    import shutil
    from collections import namedtuple

    usage_cls = namedtuple("usage", ["total", "used", "free"])
    mib = 1024 * 1024
    shim_bytes = b"SHIM" * (256 * 1024)  # 1 MiB
    grub_bytes = b"GRUB" * (2 * 1024 * 1024)  # 8 MiB

    backend = MockDiskBackend(tmp_path / "ws")
    backend.add_virtual_usb("usb_l", "Kylin LA64", 32 * (1024 ** 3))
    bundle = _make_mock_bundle(tmp_path)
    backend.install_ventoy_gpt("usb_l", reserve_mb=512, bundle=bundle)
    la_part = backend.create_gpt_partition(
        "usb_l", 128 * 1024 * 1024, "C12A7328-F81F-11D2-BA4B-00A0C93EC93B", "KYLIN"
    )
    backend.format_fat32("usb_l", la_part.index, "KYLIN")
    p3 = backend.mount_partition("usb_l", la_part.index)
    (p3 / "EFI" / "BOOT").mkdir(parents=True, exist_ok=True)
    (p3 / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").write_bytes(shim_bytes)
    (p3 / "EFI" / "BOOT" / "grubloongarch64.efi").write_bytes(grub_bytes)
    (p3 / "EFI" / "BOOT" / ".lb_marker_KYLIN").write_text("KYLIN\n", encoding="utf-8")
    backend.unmount_partition("usb_l", la_part.index, p3)

    vtoy = backend.mount_partition("usb_l", 2)
    _seed_vtoyefi_tree(vtoy)
    backend.unmount_partition("usb_l", 2, vtoy)

    def _sim_usage(p_str: str):
        root = Path(p_str)
        free = int(4.73 * mib)
        if not (root / "EFI" / "BOOT" / "BOOTMIPS.EFI").exists():
            free += int(4.58 * mib)
        if not (root / "EFI" / "BOOT" / "BOOTIA32.EFI").exists():
            free += int(4.12 * mib)
        return usage_cls(32 * mib, 32 * mib - free, free)

    monkeypatch.setattr(shutil, "disk_usage", _sim_usage)
    logs = []
    engine = MixFlashEngine(backend, bundle)
    engine._install_vtoyefi_loongarch_bridge("usb_l", la_part.index, "ABCD-EF01", logs.append)

    vtoy_after = backend.mount_partition("usb_l", 2)
    assert not (vtoy_after / "EFI" / "BOOT" / "BOOTMIPS.EFI").exists()
    assert not (vtoy_after / "grub" / "mips64el-efi").exists()
    assert not (vtoy_after / "EFI" / "BOOT" / "BOOTIA32.EFI").exists()
    assert not (vtoy_after / "grub" / "i386-efi").exists()
    # Preserved platforms
    assert (vtoy_after / "EFI" / "BOOT" / "BOOTX64.EFI").exists()
    assert (vtoy_after / "EFI" / "BOOT" / "BOOTAA64.EFI").exists()
    assert (vtoy_after / "grub" / "x86_64-efi" / "normal.mod").exists()
    assert (vtoy_after / "grub" / "i386-pc" / "normal.mod").exists()
    # All 3 LoongArch files + both bridge grub.cfg files written atomically
    assert (vtoy_after / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").read_bytes() == shim_bytes
    assert (vtoy_after / "EFI" / "BOOT" / "BOOTLOONGARCH.EFI").read_bytes() == shim_bytes
    assert (vtoy_after / "EFI" / "BOOT" / "grubloongarch64.efi").read_bytes() == grub_bytes
    assert (vtoy_after / "EFI" / "BOOT" / "grub.cfg").exists()
    assert (vtoy_after / "boot" / "grub" / "grub.cfg").exists()
    assert any("MIPS64" in m for m in logs)
    assert any("IA32" in m for m in logs)
    backend.unmount_partition("usb_l", 2, vtoy_after)


def test_vtoyefi_bridge_refuses_orphaned_shim_when_companion_grub_cannot_fit(tmp_path: Path, monkeypatch) -> None:
    import shutil
    from collections import namedtuple

    usage_cls = namedtuple("usage", ["total", "used", "free"])
    mib = 1024 * 1024
    shim_bytes = b"SHIM" * (256 * 1024)  # 1 MiB
    huge_grub = b"G" * (16 * mib)  # 16 MiB — won't fit even after reclamation

    backend = MockDiskBackend(tmp_path / "ws")
    backend.add_virtual_usb("usb_h", "Huge Kylin", 32 * (1024 ** 3))
    bundle = _make_mock_bundle(tmp_path)
    backend.install_ventoy_gpt("usb_h", reserve_mb=512, bundle=bundle)
    la_part = backend.create_gpt_partition(
        "usb_h", 128 * 1024 * 1024, "C12A7328-F81F-11D2-BA4B-00A0C93EC93B", "HUGE"
    )
    backend.format_fat32("usb_h", la_part.index, "HUGE")
    p3 = backend.mount_partition("usb_h", la_part.index)
    (p3 / "EFI" / "BOOT").mkdir(parents=True, exist_ok=True)
    (p3 / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").write_bytes(shim_bytes)
    (p3 / "EFI" / "BOOT" / "grubloongarch64.efi").write_bytes(huge_grub)
    (p3 / "EFI" / "BOOT" / ".lb_marker_HUGE").write_text("HUGE\n", encoding="utf-8")
    backend.unmount_partition("usb_h", la_part.index, p3)

    vtoy = backend.mount_partition("usb_h", 2)
    _seed_vtoyefi_tree(vtoy)
    backend.unmount_partition("usb_h", 2, vtoy)

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: usage_cls(32 * mib, 28 * mib, 4 * mib))
    logs = []
    engine = MixFlashEngine(backend, bundle)
    engine._install_vtoyefi_loongarch_bridge("usb_h", la_part.index, "9999-0000", logs.append)

    vtoy_after = backend.mount_partition("usb_h", 2)
    assert not (vtoy_after / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").exists()
    assert not (vtoy_after / "EFI" / "BOOT" / "BOOTLOONGARCH.EFI").exists()
    assert not (vtoy_after / "EFI" / "BOOT" / "grubloongarch64.efi").exists()
    assert not (vtoy_after / "EFI" / "BOOT" / "grub.cfg").exists()
    assert not (vtoy_after / "boot" / "grub" / "grub.cfg").exists()
    assert any("孤立 shim" in m for m in logs)
    backend.unmount_partition("usb_h", 2, vtoy_after)


def test_linux_mount_partition_uses_utf8_for_vfat_and_cleans_up_on_error(monkeypatch) -> None:
    import pytest
    from lineboot.core.models import DiskInfo, PartitionInfo
    from lineboot.core.platform import linux as linux_mod
    from lineboot.core.platform.base import DiskOperationError

    fake_disk = DiskInfo(
        disk_id="linux-sdb",
        device_path="/dev/sdb",
        model="Test USB",
        serial="1234",
        size_bytes=64 * (1024 ** 3),
        bus_type="USB",
        is_removable_usb=True,
        is_system=False,
        is_boot=False,
        partitions=[
            PartitionInfo(
                index=3,
                start_lba=2048,
                sector_count=204800,
                size_bytes=104857600,
                type_guid="C12A7328-F81F-11D2-BA4B-00A0C93EC93B",
                name="KYLIN",
                fs_type="vfat",
                label="KYLIN",
                mountpoint=None,
            )
        ],
    )
    backend = linux_mod.LinuxDiskBackend()
    monkeypatch.setattr(backend, "get_disk_info", lambda _did: fake_disk)

    calls = []

    def _ok_run(cmd, timeout=120):
        calls.append(list(cmd))
        return ""

    monkeypatch.setattr(linux_mod, "_run_cmd", _ok_run)
    mnt = backend.mount_partition("linux-sdb", 3)
    try:
        assert calls == [["mount", "-t", "vfat", "-o", "rw,utf8,shortname=mixed", "/dev/sdb3", str(mnt)]]
    finally:
        if mnt.exists():
            mnt.rmdir()

    fail_calls = []

    def _fail_run(cmd, timeout=120):
        fail_calls.append(list(cmd))
        raise DiskOperationError("mount failed")

    monkeypatch.setattr(linux_mod, "_run_cmd", _fail_run)
    with pytest.raises(DiskOperationError):
        backend.mount_partition("linux-sdb", 3)
    assert len(fail_calls) == 2
    assert fail_calls[0][:5] == ["mount", "-t", "vfat", "-o", "rw,utf8,shortname=mixed"]
    assert fail_calls[1][:2] == ["mount", "/dev/sdb3"]
    assert not Path(fail_calls[0][-1]).exists()
