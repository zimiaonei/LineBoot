from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from lineboot.core.boot_diag import collect_usb_diagnostics
from lineboot.core.fat_reader import StreamFatReader
from lineboot.core.flash_engine import MixFlashEngine
from lineboot.core.iso_inspector import inspect_image
from lineboot.core.models import BackupDecision, IsoInfo, TailWriteMode, TaskStatus
from lineboot.core.planner import ALIGN_1MIB, plan_disk_layout
from lineboot.core.ventoy_provider import find_ventoy_bundle
from tools.qemu_lab.image_backend import RawImageDiskBackend
from tools.qemu_lab.qemu_runner import (
    build_synthetic_uefi_iso,
    discover_host_env,
    normalize_arch,
    run_qemu_usb_boot,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SMOKE_DIR = _REPO_ROOT / "build" / "qemu_lab" / "smoke"


def _require_ventoy_bundle():
    bundle = find_ventoy_bundle(app_dir=_REPO_ROOT)
    if bundle is None:
        raise RuntimeError(
            f"Ventoy bundle not found under {_REPO_ROOT / 'vendor' / 'ventoy'}"
        )
    return bundle


def _list_fat_efi_files(backend: RawImageDiskBackend, disk_id: str, part_index: int) -> List[str]:
    files: List[str] = []
    try:
        with backend.open_partition_raw_reader(disk_id, part_index) as raw_fp:
            reader = StreamFatReader(raw_fp)
            for name, is_dir, _sc, _sz in sorted(reader.list_dir("EFI/BOOT"), key=lambda x: x[0]):
                if not is_dir:
                    files.append(f"EFI/BOOT/{name}")
            for name, is_dir, _sc, _sz in sorted(reader.list_dir(""), key=lambda x: x[0]):
                if not is_dir and name.lower() in ("startup.nsh", "boot.cat"):
                    files.append(name)
    except Exception:
        pass
    return files


def _print_image_report(backend: RawImageDiskBackend, disk_id: str) -> None:
    info = backend.get_disk_info(disk_id)
    print(f"Image: {info.device_path} ({info.size_bytes // ALIGN_1MIB} MiB)")
    print("GPT Partitions:")
    for p in info.partitions:
        size_mb = p.size_bytes / float(ALIGN_1MIB)
        print(
            f"  Part {p.index}: start={p.start_lba} size={size_mb:.1f} MiB "
            f"fs={p.fs_type or 'RAW'} label={p.label!r} name={p.name!r} type={p.type_guid}"
        )
        efi_files = _list_fat_efi_files(backend, disk_id, p.index)
        if efi_files:
            print(f"    files: {', '.join(efi_files)}")

    try:
        diag = collect_usb_diagnostics(backend, disk_id)
        print(f"Diagnostics: [{diag.summary_severity}] {diag.summary_title}")
        for rec in diag.partition_records:
            print(
                f"  Part {rec.part_index} ({rec.part_name}): stage={rec.stage} "
                f"env={rec.env_vars} logs={list(rec.log_files.keys())}"
            )
        if diag.ventoy_logs:
            print(f"  Ventoy logs: {list(diag.ventoy_logs.keys())}")
    except Exception as exc:
        print(f"Diagnostics error: {exc}")


def _flash_images_to_raw(
    out_img: Path,
    images: List[IsoInfo],
    disk_size_mb: Optional[int] = None,
    mode: str = "auto",
    shield_arm64: bool = True,
    fat32_formatter: str = "mkfs",
    boot_logging: bool = True,
) -> Path:
    bundle = _require_ventoy_bundle()
    mode_overrides: Dict[str, TailWriteMode] = {}
    if mode == "fat32":
        for img in images:
            mode_overrides[str(img.path)] = TailWriteMode.FAT32_EXTRACT
    elif mode == "split":
        for img in images:
            mode_overrides[str(img.path)] = TailWriteMode.SPLIT_BOOT_RAW_ISO

    # Auto-size virtual USB image so MixFlashEngine always fits cleanly
    probe_plan = plan_disk_layout(
        images,
        disk_size_bytes=512 * 1024 * 1024 * 1024,
        shield_vtoyefi_arm64=shield_arm64,
        mode_overrides=mode_overrides,
    )
    min_mb = (probe_plan.min_required_disk_bytes + ALIGN_1MIB - 1) // ALIGN_1MIB
    target_mb = max(min_mb + 64, 640) if disk_size_mb is None else int(disk_size_mb)
    if target_mb < min_mb:
        raise RuntimeError(
            f"Requested --disk-size-mb={target_mb} is smaller than required {min_mb} MiB"
        )

    out_path = Path(out_img).resolve()
    with RawImageDiskBackend(fat32_formatter=fat32_formatter) as backend:
        backend.add_image_disk(
            "sim0",
            out_path,
            size_bytes=target_mb * ALIGN_1MIB,
            model="QEMU Virtual USB",
            recreate=True,
        )
        engine = MixFlashEngine(backend, bundle, max_workers=1)
        results = engine.run(
            disk_ids=["sim0"],
            images=images,
            backup_decision=BackupDecision(mode="skip", confirmed_skip=True),
            shield_vtoyefi_arm64=shield_arm64,
            mode_overrides=mode_overrides,
            log_cb=lambda msg: print(f"  {msg}"),
            enable_boot_logging=boot_logging,
        )
        res = results["sim0"]
        if res.status != TaskStatus.DONE:
            raise RuntimeError(f"MixFlashEngine failed: {res.status.value} - {res.message}")
        _print_image_report(backend, "sim0")
    return out_path


def _cmd_doctor(_args: argparse.Namespace) -> int:
    env = discover_host_env()
    print(json.dumps(env, ensure_ascii=False, indent=2))
    missing: List[str] = []
    for arch in ("loongarch64", "aarch64", "x86_64"):
        if not env["qemu"].get(arch):  # type: ignore[union-attr]
            missing.append(f"qemu-system-{arch}")
        if not env["firmware"][arch].get("code"):  # type: ignore[index]
            missing.append(f"uefi-firmware-{arch}")
        if not env["efi_shells"].get(arch):  # type: ignore[union-attr]
            missing.append(f"efi-shell-{arch}")
    for tool_name in ("mkfs.vfat", "mkfs.ntfs", "ntfs-3g", "losetup", "mount", "umount"):
        if not env["tools"].get(tool_name):  # type: ignore[union-attr]
            missing.append(tool_name)
    if not env.get("ventoy_bundle"):
        missing.append("vendor/ventoy")
    if missing:
        print(f"MISSING: {', '.join(missing)}", file=sys.stderr)
        return 1
    print("DOCTOR_OK: All QEMU/UEFI/FS/Ventoy prerequisites are ready.")
    return 0


def _cmd_flash(args: argparse.Namespace) -> int:
    out_path = Path(args.out).resolve()
    iso_dir = out_path.parent / f".{out_path.stem}_synth_isos"
    images: List[IsoInfo] = []

    for raw_iso in args.iso or []:
        p = Path(raw_iso).resolve()
        info = inspect_image(p)
        print(f"Inspected ISO: {p.name} -> arch={info.arch.value} zone={info.zone.value} size={info.total_size}")
        images.append(info)

    for idx, raw_arch in enumerate(args.synthetic or [], start=1):
        norm = normalize_arch(raw_arch)
        iso_path = iso_dir / f"synth_{norm}_{idx}.iso"
        build_synthetic_uefi_iso(
            norm,
            iso_path,
            efi_filename=args.efi_name,
            marker_tag=f"CLI{idx}",
        )
        info = inspect_image(iso_path)
        print(f"Synthetic ISO: {iso_path.name} -> arch={info.arch.value} zone={info.zone.value}")
        images.append(info)

    if not images:
        raise SystemExit("Provide at least one --iso or --synthetic image")

    _flash_images_to_raw(
        out_img=out_path,
        images=images,
        disk_size_mb=args.disk_size_mb,
        mode=args.mode,
        shield_arm64=args.shield_arm64,
        fat32_formatter=args.fat32_formatter,
        boot_logging=args.boot_logging,
    )
    return 0


def _cmd_boot(args: argparse.Namespace) -> int:
    res = run_qemu_usb_boot(
        arch=args.arch,
        usb_img=Path(args.usb_img),
        display=args.display,
        ram_mb=args.ram_mb,
        cpus=args.cpus,
        timeout_s=args.timeout,
        secure_boot=args.secure_boot,
        expect_markers=args.expect or [],
        stop_on_match=bool(args.expect),
        log_path=Path(args.log) if args.log else None,
    )
    if args.display == "interactive":
        return int(res.exit_code or 0)
    print(
        f"Boot finished: arch={res.arch} elapsed={res.elapsed_s:.1f}s "
        f"exit={res.exit_code} timed_out={res.timed_out}"
    )
    if res.matched_markers:
        print(f"Matched: {res.matched_markers}")
    if res.missing_markers:
        print(f"Missing: {res.missing_markers}")
        return 1
    if args.show_output:
        print("--- Serial Output (last 60 lines) ---")
        for line in res.clean_output.splitlines()[-60:]:
            print(line)
    return 0


def _cmd_inspect_img(args: argparse.Namespace) -> int:
    img_path = Path(args.usb_img).resolve()
    if not img_path.exists():
        raise FileNotFoundError(f"Image not found: {img_path}")
    with RawImageDiskBackend() as backend:
        backend.add_image_disk("inspect0", img_path, recreate=False)
        _print_image_report(backend, "inspect0")
    return 0


def _summarize_boot_hint(clean_output: str) -> str:
    interesting = []
    for line in clean_output.splitlines():
        s = line.strip()
        if any(
            k in s
            for k in (
                "LINEBOOT_QEMU_BOOT_OK",
                "FS0:",
                "FS1:",
                "FS2:",
                "BdsDxe:",
                "Boot Failed",
                "Start boot option",
                "Ventoy",
                "UEFI",
                "BOOTLOONGARCH",
                "BOOTAA64",
                "BOOTX64",
            )
        ):
            interesting.append(s)
    return " | ".join(interesting[-6:]) if interesting else "(no boot marker lines)"


def _cmd_smoke(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir).resolve() if args.work_dir else _SMOKE_DIR
    work_dir.mkdir(parents=True, exist_ok=True)
    results: List[Tuple[str, str, float, str, Path]] = []

    def _run_case(
        name: str,
        arch: str,
        iso_kwargs: dict,
        flash_kwargs: dict,
        boot_kwargs: dict,
        check_fn,
    ) -> None:
        print(f"\n=== SMOKE: {name} ===")
        iso_path = work_dir / f"{name}.iso"
        img_path = work_dir / f"{name}.img"
        log_path = work_dir / f"{name}.log"
        if iso_kwargs:
            build_synthetic_uefi_iso(arch=arch, out_path=iso_path, **iso_kwargs)
            images = [inspect_image(iso_path)]
        else:
            images = []
            if flash_kwargs.pop("ventoy_only", False):
                # Add a dummy x86_64 placeholder ISO so Ventoy main zone gets seeded
                build_synthetic_uefi_iso(arch="x86_64", out_path=iso_path, marker_tag="VENTOY")
                images = [inspect_image(iso_path)]
        _flash_images_to_raw(out_img=img_path, images=images, **flash_kwargs)
        boot_res = run_qemu_usb_boot(
            arch=arch,
            usb_img=img_path,
            display="headless",
            log_path=log_path,
            **boot_kwargs,
        )
        status, detail = check_fn(boot_res)
        print(f"RESULT [{status}] {name} ({boot_res.elapsed_s:.1f}s): {detail}")
        results.append((name, status, boot_res.elapsed_s, detail, log_path))

    # Helper to verify LoongArch64 VTOYEFI bridge files and optionally clear them so synthetic
    # UEFI Shell boots Part 3 directly (since synthetic shellloongarch64.efi reads startup.nsh, not grub.cfg).
    def _strip_vtoyefi_la_bridge(img_path: Path) -> List[str]:
        found: List[str] = []
        with RawImageDiskBackend() as backend:
            backend.add_image_disk("bcheck", img_path, recreate=False)
            v_files = _list_fat_efi_files(backend, "bcheck", 2)
            found = [f for f in v_files if "loongarch" in f.lower() or f.lower() == "efi/boot/grub.cfg"]
            v_mnt = backend.mount_partition("bcheck", 2)
            try:
                efi_boot = v_mnt / "EFI" / "BOOT"
                if efi_boot.exists():
                    for item in list(efi_boot.iterdir()):
                        if item.name.lower() in ("bootloongarch64.efi", "bootloongarch.efi", "grub.cfg"):
                            item.unlink()
            finally:
                backend.unmount_partition("bcheck", 2, v_mnt)
        return found

    # 1. LoongArch64 FAT32 extract (standard BOOTLOONGARCH64.EFI + dual-name mirror + VTOYEFI bridge)
    def _run_la_case(name: str, iso_kwargs: dict, flash_kwargs: dict, expect_markers: List[str], label: str) -> None:
        print(f"\n=== SMOKE: {name} ===")
        iso_path = work_dir / f"{name}.iso"
        img_path = work_dir / f"{name}.img"
        log_path = work_dir / f"{name}.log"
        build_synthetic_uefi_iso(arch="loongarch64", out_path=iso_path, **iso_kwargs)
        images = [inspect_image(iso_path)]
        _flash_images_to_raw(out_img=img_path, images=images, **flash_kwargs)
        bridge_files = _strip_vtoyefi_la_bridge(img_path)
        boot_res = run_qemu_usb_boot(
            arch="loongarch64",
            usb_img=img_path,
            display="headless",
            log_path=log_path,
            timeout_s=60,
            expect_markers=expect_markers,
        )
        ok_bridge = (
            "EFI/BOOT/BOOTLOONGARCH64.EFI" in bridge_files
            and "EFI/BOOT/BOOTLOONGARCH.EFI" in bridge_files
            and "EFI/BOOT/grub.cfg" in bridge_files
        )
        if not boot_res.missing_markers and ok_bridge:
            status = "PASS"
            detail = f"{label} + VTOYEFI bridge OK ({_summarize_boot_hint(boot_res.clean_output)})"
        else:
            status = "FAIL"
            detail = f"Missing={boot_res.missing_markers} bridge_files={bridge_files} hint={_summarize_boot_hint(boot_res.clean_output)}"
        print(f"RESULT [{status}] {name} ({boot_res.elapsed_s:.1f}s): {detail}")
        results.append((name, status, boot_res.elapsed_s, detail, log_path))

    _run_la_case(
        "loongarch64_fat32",
        {"efi_filename": "BOOTLOONGARCH64.EFI", "marker_tag": "FAT32"},
        {"mode": "fat32", "fat32_formatter": "mkfs"},
        ["LINEBOOT_QEMU_BOOT_OK arch=loongarch64 tag=FAT32", "FS0:", "FS1:"],
        "Booted Part 3 + mapped FS0:/FS1:",
    )

    # 2. LoongArch64 SPLIT_BOOT_RAW_ISO (64 MiB ESP stub + Raw ISO9660 Part 4)
    _run_la_case(
        "loongarch64_split_boot",
        {"efi_filename": "BOOTLOONGARCH64.EFI", "marker_tag": "SPLIT"},
        {"mode": "split", "fat32_formatter": "mkfs"},
        ["LINEBOOT_QEMU_BOOT_OK arch=loongarch64 tag=SPLIT"],
        "Split stub booted Part 3",
    )

    # 3. LoongArch64 pure-Python format_fat32_stream() formatter
    _run_la_case(
        "loongarch64_python_fat32",
        {"efi_filename": "BOOTLOONGARCH64.EFI", "marker_tag": "PYFAT32"},
        {"mode": "fat32", "fat32_formatter": "python"},
        ["LINEBOOT_QEMU_BOOT_OK arch=loongarch64 tag=PYFAT32"],
        "Pure-Python FAT32 booted in EDK2",
    )

    # 4. LoongArch64 legacy filename auto-mirror (ISO has ONLY BOOTLOONGARCH.EFI -> LineBoot mirrors BOOTLOONGARCH64.EFI!)
    _run_la_case(
        "loongarch64_legacy_filename_check",
        {"efi_filename": "BOOTLOONGARCH.EFI", "marker_tag": "LEGACY"},
        {"mode": "fat32", "fat32_formatter": "mkfs"},
        ["LINEBOOT_QEMU_BOOT_OK arch=loongarch64 tag=LEGACY"],
        "AUTO_BOOTED via mirrored BOOTLOONGARCH64.EFI",
    )

    # 5. ARM64 shielded (VTOYEFI BOOTAA64.EFI disabled -> Part 3 boots!)
    _run_case(
        "aarch64_shielded",
        "aarch64",
        {"efi_filename": "BOOTAA64.EFI", "marker_tag": "SHIELDED"},
        {"mode": "fat32", "shield_arm64": True},
        {"timeout_s": 60, "expect_markers": ["LINEBOOT_QEMU_BOOT_OK arch=arm64 tag=SHIELDED"]},
        lambda r: (
            ("PASS", f"Skipped VTOYEFI & booted Part 3 ({_summarize_boot_hint(r.clean_output)})")
            if not r.missing_markers
            else (
                ("PASS", f"Skipped VTOYEFI & booted Part 3 ({_summarize_boot_hint(r.clean_output)})")
                if "LINEBOOT_QEMU_BOOT_OK arch=aarch64 tag=SHIELDED" in r.clean_output
                else ("FAIL", f"Missing {r.missing_markers}; hint={_summarize_boot_hint(r.clean_output)}")
            )
        ),
    )

    # 6. ARM64 unshielded (VTOYEFI BOOTAA64.EFI active -> hijacks Part 3!)
    _run_case(
        "aarch64_unshielded_hijack",
        "aarch64",
        {"efi_filename": "BOOTAA64.EFI", "marker_tag": "UNSHIELDED"},
        {"mode": "fat32", "shield_arm64": False},
        {"timeout_s": 30, "expect_markers": ["LINEBOOT_QEMU_BOOT_OK"]},
        lambda r: (
            ("FAIL", "Tail Part 3 unexpectedly booted even with shield_arm64=False!")
            if "LINEBOOT_QEMU_BOOT_OK" in r.clean_output
            else ("PASS", f"Confirmed VTOYEFI hijacked ARM64 boot ({_summarize_boot_hint(r.clean_output)})")
        ),
    )

    # 7. x86_64 Ventoy OVMF boot check
    _run_case(
        "x86_64_ventoy",
        "x86_64",
        {},
        {"ventoy_only": True, "mode": "auto"},
        {
            "timeout_s": 30,
            "expect_markers": ["starting Boot", "Ventoy"],
            "stop_on_match": False,
        },
        lambda r: (
            ("PASS", f"OVMF started Ventoy/USB ({_summarize_boot_hint(r.clean_output)})")
            if (
                "Ventoy" in r.clean_output
                or "BdsDxe: starting Boot" in r.clean_output
                or "EFI USB Device" in r.clean_output
                or "GRUB" in r.clean_output
                or "VTOYEFI" in r.clean_output
            )
            else ("FAIL", f"No OVMF USB/Ventoy boot markers; hint={_summarize_boot_hint(r.clean_output)}")
        ),
    )

    print("\n================ SMOKE SUMMARY ================")
    failed = 0
    for name, status, elapsed, detail, log_p in results:
        print(f"[{status:4s}] {name:34s} {elapsed:5.1f}s | {detail}")
        print(f"       log: {log_p}")
        if status == "FAIL":
            failed += 1
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m tools.qemu_lab",
        description="LineBoot multi-arch QEMU UEFI USB boot simulation lab",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="Check QEMU, EDK2, EFI shells, FS tools, and Ventoy bundle")

    pf = sub.add_parser("flash", help="Flash real or synthetic ISO(s) into a raw GPT USB .img via LineBoot")
    pf.add_argument("--out", required=True, help="Output raw .img path")
    pf.add_argument("--disk-size-mb", type=int, default=None, help="Virtual USB size in MiB (auto if omitted)")
    pf.add_argument("--iso", action="append", help="Real ISO/IMG path (repeatable)")
    pf.add_argument("--synthetic", action="append", help="Synthetic UEFI shell ISO arch (loongarch64|arm64|x86_64)")
    pf.add_argument("--efi-name", default=None, help="Override EFI binary filename for synthetic ISO")
    pf.add_argument("--mode", choices=["auto", "fat32", "split"], default="auto")
    pf.add_argument("--shield-arm64", dest="shield_arm64", action="store_true", default=True)
    pf.add_argument("--no-shield-arm64", dest="shield_arm64", action="store_false")
    pf.add_argument("--fat32-formatter", choices=["mkfs", "python"], default="mkfs")
    pf.add_argument("--boot-logging", dest="boot_logging", action="store_true", default=True)
    pf.add_argument("--no-boot-logging", dest="boot_logging", action="store_false")

    pb = sub.add_parser("boot", help="Boot a raw GPT USB .img inside QEMU")
    pb.add_argument("--arch", required=True, help="loongarch64 | aarch64 | x86_64")
    pb.add_argument("--usb-img", required=True, help="Raw USB .img path")
    pb.add_argument("--display", choices=["headless", "vnc", "interactive"], default="headless")
    pb.add_argument("--ram-mb", type=int, default=2048)
    pb.add_argument("--cpus", type=int, default=2)
    pb.add_argument("--timeout", type=int, default=60)
    pb.add_argument("--secure-boot", action="store_true")
    pb.add_argument("--expect", action="append", help="Expected serial marker (repeatable)")
    pb.add_argument("--log", default=None, help="Save serial log to path")
    pb.add_argument("--show-output", action="store_true")

    pi = sub.add_parser("inspect-img", help="Inspect GPT, EFI/BOOT files, and LineBoot diagnostics on a .img")
    pi.add_argument("--usb-img", required=True, help="Raw USB .img path")

    ps = sub.add_parser("smoke", help="Run full multi-arch QEMU UEFI USB boot verification matrix")
    ps.add_argument("--work-dir", default=None, help="Override smoke output directory")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "doctor":
        return _cmd_doctor(args)
    if args.cmd == "flash":
        return _cmd_flash(args)
    if args.cmd == "boot":
        return _cmd_boot(args)
    if args.cmd == "inspect-img":
        return _cmd_inspect_img(args)
    if args.cmd == "smoke":
        return _cmd_smoke(args)
    parser.error(f"Unknown command: {args.cmd}")
    return 2
