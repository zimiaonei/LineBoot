from __future__ import annotations

import gzip
import lzma
from pathlib import Path

import pytest

from lineboot.core.boot_diag import (
    GRUBENV_SIZE,
    VENTOY_LOG_DIR,
    VENTOY_MARKER,
    build_cpio_newc,
    build_grubenv_bytes,
    build_initrd_diag_overlay,
    clear_usb_boot_logs,
    collect_usb_diagnostics,
    diagnose_partition_record,
    format_diag_report_text,
    install_tail_boot_logging,
    parse_cpio_newc,
    parse_grubenv_bytes,
)
from lineboot.core.clone_engine import MasterCloneEngine, inspect_master_disk
from lineboot.core.fat_reader import build_minimal_fat16_image
from lineboot.core.flash_engine import MixFlashEngine
from lineboot.core.iso_inspector import inspect_image
from lineboot.core.models import BackupDecision, CpuArch, TailWriteMode, TaskStatus
from lineboot.core.platform.mock import MockDiskBackend
from lineboot.core.ventoy_provider import VentoyBundle
from tests.fixtures.iso_factory import (
    make_kylin_loongarch_iso,
    make_windows_x64_iso,
)


def _make_bundle(tmp_path: Path) -> VentoyBundle:
    vdir = tmp_path / "vtoy"
    (vdir / "boot").mkdir(parents=True)
    (vdir / "ventoy").mkdir(parents=True)
    boot = vdir / "boot" / "boot.img"
    core = vdir / "boot" / "core.img.xz"
    disk = vdir / "ventoy" / "ventoy.disk.img.xz"
    boot.write_bytes(b"\x00" * 512)
    core.write_bytes(lzma.compress(b"CORE"))
    vtoy_fat = build_minimal_fat16_image(
        {"EFI/BOOT/BOOTX64.EFI": b"MZ-X64", "EFI/BOOT/BOOTAA64.EFI": b"MZ-ARM64"},
        volume_label="VTOYEFI",
    )
    disk.write_bytes(lzma.compress(vtoy_fat))
    return VentoyBundle(vdir, "1.0.99", False, True, boot, core, disk)


def test_grubenv_exact_1024_roundtrip_and_overflow() -> None:
    raw = build_grubenv_bytes(
        {"lb_status": "never_booted", "lb_part": "KYLIN-LA64-1", "lb_arch": "loongarch64"}
    )
    assert len(raw) == GRUBENV_SIZE
    assert b"\r" not in raw
    parsed = parse_grubenv_bytes(raw)
    assert parsed["lb_status"] == "never_booted"
    assert parsed["lb_part"] == "KYLIN-LA64-1"
    assert parsed["lb_arch"] == "loongarch64"

    with pytest.raises(ValueError, match="1024"):
        build_grubenv_bytes({f"k{i}": "x" * 180 for i in range(10)})


def test_cpio_newc_and_initrd_diag_overlay() -> None:
    gz_bytes = build_initrd_diag_overlay(".lb_marker_TEST", "KYLIN-LA64-1")
    raw_cpio = gzip.decompress(gz_bytes)
    entries = parse_cpio_newc(raw_cpio)

    for required_dir in (
        "scripts",
        "scripts/panic",
        "usr/lib/dracut/hooks/emergency",
    ):
        assert required_dir in entries
        assert (entries[required_dir][1] & 0o170000) == 0o040000

    # Usr-merge safety guard: never ship a top-level lib/ directory that breaks /lib -> usr/lib symlink
    for forbidden in ("lib", "lib/dracut", "lib/dracut/hooks/emergency", "lib64", "bin", "sbin"):
        assert forbidden not in entries

    for hook in (
        "scripts/panic/99lineboot_log",
        "usr/lib/dracut/hooks/emergency/99-lineboot-log.sh",
    ):
        data, mode = entries[hook]
        assert mode == 0o100755
        assert b"\r\n" not in data
        assert data.startswith(b"#!/bin/sh\n")
        assert b".lb_marker_TEST" in data
        assert VENTOY_MARKER.encode("utf-8") in data


def test_install_tail_boot_logging_fat32_and_split_idempotent(tmp_path: Path) -> None:
    fat_dir = tmp_path / "fat_esp"
    cfg = fat_dir / "EFI" / "BOOT" / "grub.cfg"
    cfg.parent.mkdir(parents=True)
    orig = (
        "set timeout=5\n"
        'menuentry "Install Kylin" {\n'
        "    linux /casper/vmlinuz boot=casper quiet --\n"
        "    initrd /casper/initrd.lz\n"
        "}\n"
    )
    cfg.write_text(orig, encoding="utf-8")

    env_path = install_tail_boot_logging(
        fat_dir, "KYLIN-LA64-1", CpuArch.LOONGARCH64, TailWriteMode.FAT32_EXTRACT
    )
    # Call twice to verify idempotency
    install_tail_boot_logging(
        fat_dir, "KYLIN-LA64-1", CpuArch.LOONGARCH64, TailWriteMode.FAT32_EXTRACT
    )

    assert len(env_path.read_bytes()) == GRUBENV_SIZE
    assert (fat_dir / "EFI" / "BOOT" / "lb-diag.cpio.gz").exists()
    assert (fat_dir / "EFI" / "BOOT" / ".lb_marker_KYLIN-LA64-1").exists()
    assert cfg.with_suffix(".cfg.orig").read_text(encoding="utf-8") == orig

    text = cfg.read_text(encoding="utf-8")
    assert text.count("# BEGIN LINEBOOT BOOTLOG HEADER") == 1
    assert text.count("# BEGIN LINEBOOT FALLBACK MENU") == 1
    assert text.count("/EFI/BOOT/lb-diag.cpio.gz") == 1
    assert "err_kernel_failed" in text
    assert "err_initrd_failed" in text
    assert "kernel_handed_off" in text
    assert "Original Boot" in text

    # Split boot stub mode
    stub_dir = tmp_path / "stub_esp"
    env_stub = install_tail_boot_logging(
        stub_dir,
        "KYLIN-LA64-2-BOOT",
        CpuArch.LOONGARCH64,
        TailWriteMode.SPLIT_BOOT_RAW_ISO,
        iso_volume_label="Kylin-LA64-Big",
        enable_initrd_overlay=False,
        fallback_kernel_path="/casper/vmlinuz",
    )
    assert len(env_stub.read_bytes()) == GRUBENV_SIZE
    stub_txt = (stub_dir / "EFI" / "BOOT" / "grub.cfg").read_text(encoding="utf-8")
    assert "err_iso_not_found" in stub_txt
    assert "iso_grub_loaded" in stub_txt
    assert 'search --no-floppy --set=lb_iso_root --file "/casper/vmlinuz"' in stub_txt
    assert 'set lb_iso_root=""' in stub_txt
    assert 'set root="$lb_iso_root"' in stub_txt


def test_boot_diag_skips_save_env_when_efi_lacks_loadenv(tmp_path: Path) -> None:
    # Case 1: standalone >=64 KiB PE without save_env and no loadenv.mod
    esp1 = tmp_path / "esp_no_loadenv"
    cfg1 = esp1 / "EFI" / "BOOT" / "grub.cfg"
    cfg1.parent.mkdir(parents=True)
    (esp1 / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").write_bytes(b"MZ" + b"\x00" * 70000)
    cfg1.write_text(
        'menuentry "Alpine" {\n    linux /boot/vmlinuz-lts quiet\n    initrd /boot/initramfs-lts\n}\n',
        encoding="utf-8",
    )
    env1 = install_tail_boot_logging(
        esp1, "ALPINE-LA64-1", CpuArch.LOONGARCH64, TailWriteMode.FAT32_EXTRACT
    )
    parsed1 = parse_grubenv_bytes(env1.read_bytes())
    assert parsed1["lb_save_env"] == "unsupported"
    txt1 = cfg1.read_text(encoding="utf-8")
    assert "insmod loadenv" not in txt1
    non_comment_1 = "\n".join(
        ln for ln in txt1.splitlines() if not ln.strip().startswith("#")
    )
    assert "save_env" not in non_comment_1
    assert "Original Boot" in txt1
    diag1 = diagnose_partition_record(3, "ALPINE-LA64-1", parsed1, {})
    assert diag1.severity == "info"
    assert any("save_env" in a for a in diag1.advice)

    # Case 2: >=64 KiB PE with built-in save_env and no loadenv.mod
    esp2 = tmp_path / "esp_builtin_saveenv"
    cfg2 = esp2 / "EFI" / "BOOT" / "grub.cfg"
    cfg2.parent.mkdir(parents=True)
    (esp2 / "EFI" / "BOOT" / "BOOTLOONGARCH64.EFI").write_bytes(
        b"MZ" + b"\x00" * 40000 + b"save_env" + b"\x00" * 40000
    )
    cfg2.write_text(
        'menuentry "Kylin" {\n    linux /casper/vmlinuz quiet\n    initrd /casper/initrd.lz\n}\n',
        encoding="utf-8",
    )
    env2 = install_tail_boot_logging(
        esp2, "KYLIN-LA64-1", CpuArch.LOONGARCH64, TailWriteMode.FAT32_EXTRACT
    )
    parsed2 = parse_grubenv_bytes(env2.read_bytes())
    assert parsed2["lb_save_env"] == "ok"
    txt2 = cfg2.read_text(encoding="utf-8")
    assert "insmod loadenv" not in txt2
    assert "save_env -f $lb_env" in txt2


def test_diagnose_partition_record_rules() -> None:
    r0 = diagnose_partition_record(3, "KYLIN-LA64-1", {"lb_status": "never_booted"}, {})
    assert r0.severity == "info"
    assert any("Secure Boot" in a for a in r0.advice)

    r1 = diagnose_partition_record(3, "KYLIN-LA64-1-BOOT", {"lb_status": "err_iso_not_found"}, {})
    assert r1.severity == "error"
    assert "ISO9660" in r1.title

    r2 = diagnose_partition_record(3, "KYLIN-LA64-1", {"lb_status": "err_kernel_failed"}, {})
    assert r2.severity == "error"
    assert "vmlinuz" in r2.title

    r3 = diagnose_partition_record(
        3,
        "KYLIN-LA64-1",
        {"lb_status": "kernel_handed_off"},
        {"boot_error_1.log": "Unable to find a medium containing a live file system\n"},
    )
    assert r3.severity == "error"
    assert "live file system" in r3.title

    r4 = diagnose_partition_record(
        3,
        "KYLIN-LA64-1",
        {"lb_status": "kernel_handed_off"},
        {"boot_error_2.log": "xhci_hcd 0000:00:14.0: device descriptor read/64, error -71\n"},
    )
    assert r4.severity == "error"
    assert "xHCI" in r4.title or "USB" in r4.title

    r5 = diagnose_partition_record(
        3,
        "KYLIN-LA64-1",
        {"lb_status": "kernel_handed_off"},
        {"boot_error_3.log": "SQUASHFS error: Failed to read block 0x123\n"},
    )
    assert r5.severity == "error"
    assert "squashfs" in r5.title


def test_end_to_end_collect_clear_and_clone_skips_old_error_logs(tmp_path: Path) -> None:
    gb = 1024 ** 3
    backend = MockDiskBackend(tmp_path / "ws")
    backend.add_virtual_usb("master", "Master 64G", 64 * gb)
    backend.add_virtual_usb("target", "Target 64G", 64 * gb)
    bundle = _make_bundle(tmp_path)

    win_iso = inspect_image(make_windows_x64_iso(tmp_path / "Win11.iso"))
    la_iso = inspect_image(make_kylin_loongarch_iso(tmp_path / "Kylin-LA64.iso"))
    res = MixFlashEngine(backend, bundle).run(
        disk_ids=["master"],
        images=[win_iso, la_iso],
        backup_decision=BackupDecision(mode="none"),
        enable_boot_logging=True,
    )
    assert res["master"].status == TaskStatus.DONE

    # Simulate target boot failure on master
    p1 = backend.mount_partition("master", 1)
    assert (p1 / VENTOY_LOG_DIR / VENTOY_MARKER).exists()
    (p1 / VENTOY_LOG_DIR / "boot_error_1.log").write_text(
        "dmesg: SQUASHFS error: Unable to read data cache entry\n", encoding="utf-8"
    )
    backend.unmount_partition("master", 1, p1)

    p3 = backend.mount_partition("master", 3)
    (p3 / "EFI" / "BOOT" / "lineboot.env").write_bytes(
        build_grubenv_bytes({"lb_status": "kernel_handed_off", "lb_part": "KYLIN-LA64-1", "lb_arch": "loongarch64"})
    )
    backend.unmount_partition("master", 3, p3)

    report = collect_usb_diagnostics(backend, "master")
    assert report.summary_severity == "error"
    assert "squashfs" in report.summary_title.lower()
    txt = format_diag_report_text(report)
    assert "boot_error_1.log" in txt
    assert "KYLIN-LA64-1" in txt

    # Clone master -> target MUST skip old boot_error_1.log while keeping .lineboot_usb
    summary = inspect_master_disk(backend, "master")
    assert "LINEBOOT_LOGS/boot_error_1.log" not in summary.ventoy_files
    assert "LINEBOOT_LOGS/.lineboot_usb" in summary.ventoy_files
    cres = MasterCloneEngine(backend, bundle).run(
        master_disk_id="master",
        target_disk_ids=["target"],
        backup_decision=BackupDecision(mode="none"),
    )
    assert cres["target"].status == TaskStatus.DONE
    tp1 = backend.mount_partition("target", 1)
    assert (tp1 / VENTOY_LOG_DIR / VENTOY_MARKER).exists()
    assert not (tp1 / VENTOY_LOG_DIR / "boot_error_1.log").exists()
    backend.unmount_partition("target", 1, tp1)

    # Clear logs & verify lineboot.env reset to exact 1024-byte never_booted
    cleared = clear_usb_boot_logs(backend, "master")
    assert cleared >= 2
    after = collect_usb_diagnostics(backend, "master")
    assert after.summary_severity == "info"
    assert not after.ventoy_logs
    p3_after = backend.mount_partition("master", 3)
    env_raw = (p3_after / "EFI" / "BOOT" / "lineboot.env").read_bytes()
    assert len(env_raw) == GRUBENV_SIZE
    assert parse_grubenv_bytes(env_raw)["lb_status"] == "never_booted"
    backend.unmount_partition("master", 3, p3_after)
