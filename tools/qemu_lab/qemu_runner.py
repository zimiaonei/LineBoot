from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import pycdlib

from lineboot.core.ventoy_provider import find_ventoy_bundle

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")

_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class QemuRunResult:
    arch: str
    usb_img: Path
    command: List[str]
    elapsed_s: float
    exit_code: Optional[int]
    timed_out: bool
    matched_markers: List[str] = field(default_factory=list)
    missing_markers: List[str] = field(default_factory=list)
    raw_output: str = ""
    clean_output: str = ""
    log_path: Optional[Path] = None


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _first_existing(candidates: List[str]) -> Optional[str]:
    for cand in candidates:
        if Path(cand).is_file():
            return cand
    return None


def normalize_arch(arch: str) -> str:
    low = (arch or "").strip().lower()
    if low in ("loongarch64", "loong64", "la64"):
        return "loongarch64"
    if low in ("aarch64", "arm64", "aa64"):
        return "aarch64"
    if low in ("x86_64", "x64", "amd64"):
        return "x86_64"
    raise ValueError(f"Unsupported architecture: {arch!r}")


def default_efi_filename(arch: str) -> str:
    norm = normalize_arch(arch)
    if norm == "loongarch64":
        return "BOOTLOONGARCH64.EFI"
    if norm == "aarch64":
        return "BOOTAA64.EFI"
    return "BOOTX64.EFI"


def discover_host_env() -> Dict[str, object]:
    """Discover installed QEMU binaries, EDK2 firmwares, EFI shells, FS tools, and Ventoy bundle."""
    bundle = find_ventoy_bundle(app_dir=_REPO_ROOT)
    kvm_ok = False
    kvm_path = Path("/dev/kvm")
    if kvm_path.exists():
        kvm_ok = os.access(str(kvm_path), os.R_OK | os.W_OK)

    env: Dict[str, object] = {
        "qemu": {
            "loongarch64": shutil.which("qemu-system-loongarch64"),
            "aarch64": shutil.which("qemu-system-aarch64"),
            "x86_64": shutil.which("qemu-system-x86_64"),
            "qemu_img": shutil.which("qemu-img"),
        },
        "kvm_available": kvm_ok,
        "firmware": {
            "loongarch64": {
                "code": _first_existing(["/usr/share/qemu-efi-loongarch64/QEMU_EFI.fd"]),
                "vars": _first_existing(["/usr/share/qemu-efi-loongarch64/QEMU_VARS.fd"]),
                "secboot_code": None,
                "secboot_vars": None,
            },
            "aarch64": {
                "code": _first_existing(
                    [
                        "/usr/share/AAVMF/AAVMF_CODE.no-secboot.fd",
                        "/usr/share/AAVMF/AAVMF_CODE.fd",
                    ]
                ),
                "vars": _first_existing(["/usr/share/AAVMF/AAVMF_VARS.fd"]),
                "secboot_code": _first_existing(["/usr/share/AAVMF/AAVMF_CODE.secboot.fd"]),
                "secboot_vars": _first_existing(["/usr/share/AAVMF/AAVMF_VARS.ms.fd"]),
            },
            "x86_64": {
                "code": _first_existing(
                    [
                        "/usr/share/OVMF/OVMF_CODE_4M.fd",
                        "/usr/share/OVMF/OVMF_CODE.fd",
                    ]
                ),
                "vars": _first_existing(
                    [
                        "/usr/share/OVMF/OVMF_VARS_4M.fd",
                        "/usr/share/OVMF/OVMF_VARS.fd",
                    ]
                ),
                "secboot_code": _first_existing(
                    [
                        "/usr/share/OVMF/OVMF_CODE_4M.secboot.fd",
                        "/usr/share/OVMF/OVMF_CODE.secboot.fd",
                    ]
                ),
                "secboot_vars": _first_existing(
                    [
                        "/usr/share/OVMF/OVMF_VARS_4M.ms.fd",
                        "/usr/share/OVMF/OVMF_VARS.ms.fd",
                    ]
                ),
            },
        },
        "efi_shells": {
            "loongarch64": _first_existing(
                ["/usr/share/efi-shell-loongarch64/shellloongarch64.efi"]
            ),
            "aarch64": _first_existing(["/usr/share/efi-shell-aa64/shellaa64.efi"]),
            "x86_64": _first_existing(["/usr/share/efi-shell-x64/shellx64.efi"]),
        },
        "tools": {
            "mkfs.vfat": shutil.which("mkfs.vfat"),
            "mkfs.ntfs": shutil.which("mkfs.ntfs"),
            "ntfs-3g": shutil.which("ntfs-3g"),
            "losetup": shutil.which("losetup"),
            "mount": shutil.which("mount"),
            "umount": shutil.which("umount"),
            "mcopy": shutil.which("mcopy"),
            "sgdisk": shutil.which("sgdisk"),
            "parted": shutil.which("parted"),
        },
        "pycdlib_version": getattr(pycdlib, "__version__", "installed"),
        "ventoy_bundle": (
            {
                "root_dir": str(bundle.root_dir),
                "version": bundle.version,
                "has_boot_img": bool(bundle.boot_img and bundle.boot_img.exists()),
                "has_core_img_xz": bool(bundle.core_img_xz and bundle.core_img_xz.exists()),
                "has_disk_img_xz": bool(bundle.disk_img_xz and bundle.disk_img_xz.exists()),
            }
            if bundle is not None
            else None
        ),
    }
    return env


def _iso_ident(name: str, is_dir: bool = False) -> str:
    upper = name.upper()
    if is_dir:
        cleaned = re.sub(r"[^A-Z0-9_]", "_", upper)[:31]
        return cleaned or "DIR"
    if "." in upper:
        base, ext = upper.rsplit(".", 1)
        b_clean = re.sub(r"[^A-Z0-9_]", "_", base)[:16] or "FILE"
        e_clean = re.sub(r"[^A-Z0-9_]", "_", ext)[:8] or "DAT"
        return f"{b_clean}.{e_clean};1"
    return (re.sub(r"[^A-Z0-9_]", "_", upper)[:20] or "FILE") + ".;1"


def build_synthetic_uefi_iso(
    arch: str,
    out_path: Path,
    efi_filename: Optional[str] = None,
    marker_tag: str = "SMOKE",
    volume_id: Optional[str] = None,
    pad_large_file_mb: int = 0,
    auto_shutdown: bool = True,
) -> Path:
    """Build a synthetic ISO9660+RockRidge image embedding the real PE32+ UEFI Shell for arch."""
    norm = normalize_arch(arch)
    env = discover_host_env()
    shell_path = env["efi_shells"].get(norm)  # type: ignore[union-attr]
    if not shell_path:
        raise FileNotFoundError(f"Missing EFI shell binary for {norm}")
    efi_bytes = Path(shell_path).read_bytes()
    efi_name = (efi_filename or default_efi_filename(norm)).strip()

    if volume_id is None:
        short = "LA64" if norm == "loongarch64" else ("ARM64" if norm == "aarch64" else "X64")
        volume_id = f"LB-QEMU-{short}-{marker_tag}"[:32]

    nsh_lines = [
        "@echo -off",
        f"echo LINEBOOT_QEMU_BOOT_OK arch={norm} tag={marker_tag}",
        "map -r",
        "ls EFI\\BOOT",
    ]
    if auto_shutdown:
        nsh_lines.append("reset -s")
    nsh_bytes = ("\r\n".join(nsh_lines) + "\r\n").encode("ascii")

    grub_cfg = (
        "set timeout=5\n"
        f'menuentry "Synthetic {norm} {marker_tag}" {{\n'
        f"    linux /casper/vmlinuz boot=casper CDLABEL={volume_id} quiet --\n"
        "    initrd /casper/initrd.lz\n"
        "}\n"
    ).encode("utf-8")

    files: Dict[str, bytes] = {
        f"EFI/BOOT/{efi_name}": efi_bytes,
        "startup.nsh": nsh_bytes,
        "EFI/BOOT/startup.nsh": nsh_bytes,
        "EFI/BOOT/grub.cfg": grub_cfg,
        "boot/grub/grub.cfg": grub_cfg,
        "casper/vmlinuz": b"VMLINUZ-SYNTH-" + norm.encode("ascii") * 16,
        "casper/initrd.lz": b"INITRD-SYNTH-" + norm.encode("ascii") * 16,
        "casper/filesystem.squashfs": b"SQUASH-SYNTH" * 64,
    }

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09", vol_ident=volume_id[:32])

    created_dirs = {"/"}
    dir_map: Dict[str, str] = {"": "/"}

    def _ensure_dir(rel_dir: str) -> str:
        if rel_dir in dir_map:
            return dir_map[rel_dir]
        cur_rel = ""
        cur_iso = "/"
        for part in rel_dir.split("/"):
            nxt_rel = f"{cur_rel}/{part}" if cur_rel else part
            if nxt_rel in dir_map:
                cur_rel = nxt_rel
                cur_iso = dir_map[nxt_rel]
                continue
            seg = _iso_ident(part, is_dir=True)
            cand = (cur_iso.rstrip("/") + "/" + seg) if cur_iso != "/" else "/" + seg
            seq = 1
            while cand in created_dirs:
                cand = (cur_iso.rstrip("/") + f"/{seg[:24]}_{seq}") if cur_iso != "/" else f"/{seg[:24]}_{seq}"
                seq += 1
            created_dirs.add(cand)
            iso.add_directory(iso_path=cand, rr_name=part)
            dir_map[nxt_rel] = cand
            cur_rel = nxt_rel
            cur_iso = cand
        return cur_iso

    used_files = set()
    for rel_path, content in files.items():
        clean = rel_path.replace("\\", "/").strip("/")
        if "/" in clean:
            parent_rel, fname = clean.rsplit("/", 1)
            parent_iso = _ensure_dir(parent_rel)
        else:
            parent_iso, fname = "/", clean
        f_ident = _iso_ident(fname, is_dir=False)
        f_iso = (parent_iso.rstrip("/") + "/" + f_ident) if parent_iso != "/" else "/" + f_ident
        seq = 1
        while f_iso in used_files:
            base_part = f_ident.split(".", 1)[0][:12]
            ext_part = f_ident.split(".", 1)[1] if "." in f_ident else "DAT;1"
            f_iso = parent_iso.rstrip("/") + f"/{base_part}_{seq}.{ext_part}"
            seq += 1
        used_files.add(f_iso)
        iso.add_fp(io.BytesIO(content), len(content), iso_path=f_iso, rr_name=fname)

    if pad_large_file_mb > 0:
        pad_bytes = b"\x00" * (int(pad_large_file_mb) * 1024 * 1024)
        casper_iso = _ensure_dir("casper")
        iso.add_fp(
            io.BytesIO(pad_bytes),
            len(pad_bytes),
            iso_path=casper_iso.rstrip("/") + "/PAD_DATA.BIN;1",
            rr_name="pad_data.bin",
        )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    iso.write(str(out_path))
    iso.close()
    return out_path


def _build_qemu_command(
    norm_arch: str,
    usb_img: Path,
    code_fd: str,
    vars_copy: Optional[Path],
    display: str,
    ram_mb: int,
    cpus: int,
    kvm_ok: bool,
    extra_iso: Optional[Path],
) -> List[str]:
    env = discover_host_env()
    qemu_bin = env["qemu"].get(norm_arch)  # type: ignore[union-attr]
    if not qemu_bin:
        raise FileNotFoundError(f"QEMU binary missing for {norm_arch}")

    cmd: List[str] = [str(qemu_bin)]
    if norm_arch == "loongarch64":
        cmd.extend(["-M", "virt,pflash0=rom,pflash1=efivars", "-cpu", "la464"])
        cmd.extend(["-smp", str(cpus), "-m", str(ram_mb)])
        cmd.extend(
            [
                "-blockdev",
                f"node-name=rom,driver=file,read-only=true,filename={code_fd}",
            ]
        )
        if vars_copy is not None:
            cmd.extend(
                [
                    "-blockdev",
                    f"node-name=efivars,driver=file,filename={vars_copy}",
                ]
            )
    elif norm_arch == "aarch64":
        cmd.extend(["-M", "virt,pflash0=rom,pflash1=efivars", "-cpu", "cortex-a72"])
        cmd.extend(["-smp", str(cpus), "-m", str(ram_mb)])
        cmd.extend(
            [
                "-blockdev",
                f"node-name=rom,driver=file,read-only=true,filename={code_fd}",
            ]
        )
        if vars_copy is not None:
            cmd.extend(
                [
                    "-blockdev",
                    f"node-name=efivars,driver=file,filename={vars_copy}",
                ]
            )
    else:
        accel = "kvm" if kvm_ok else "tcg"
        cmd.extend(["-M", "q35", "-accel", accel, "-cpu", "max"])
        cmd.extend(["-smp", str(cpus), "-m", str(ram_mb)])
        cmd.extend(
            [
                "-drive",
                f"if=pflash,format=raw,readonly=on,file={code_fd}",
            ]
        )
        if vars_copy is not None:
            cmd.extend(
                [
                    "-drive",
                    f"if=pflash,format=raw,file={vars_copy}",
                ]
            )

    # Real xHCI USB 3.0 controller + removable USB mass storage device
    cmd.extend(
        [
            "-device",
            "qemu-xhci,id=xhci",
            "-drive",
            f"id=usbdisk,if=none,format=raw,file={usb_img}",
            "-device",
            "usb-storage,drive=usbdisk,bus=xhci.0,removable=on",
        ]
    )

    if extra_iso is not None:
        cmd.extend(
            [
                "-drive",
                f"id=cd0,if=none,format=raw,readonly=on,media=cdrom,file={extra_iso}",
                "-device",
                "usb-storage,drive=cd0,bus=xhci.0,removable=on",
            ]
        )

    if display == "headless":
        if norm_arch == "x86_64":
            cmd.extend(["-vga", "none"])
        cmd.extend(["-display", "none", "-serial", "stdio", "-monitor", "none"])
    elif display == "vnc":
        if norm_arch == "x86_64":
            cmd.extend(["-vga", "std"])
        else:
            cmd.extend(["-device", "virtio-gpu-pci"])
        cmd.extend(
            [
                "-device",
                "usb-kbd,bus=xhci.0",
                "-device",
                "usb-tablet,bus=xhci.0",
                "-vnc",
                "0.0.0.0:1",
                "-serial",
                "stdio",
                "-monitor",
                "none",
            ]
        )
    elif display == "interactive":
        if norm_arch == "x86_64":
            cmd.extend(["-vga", "none"])
        cmd.extend(["-display", "none", "-serial", "mon:stdio"])
    else:
        raise ValueError(f"Unsupported display mode: {display!r}")

    return cmd


def run_qemu_usb_boot(
    arch: str,
    usb_img: Path,
    display: str = "headless",
    ram_mb: int = 2048,
    cpus: int = 2,
    timeout_s: int = 60,
    secure_boot: bool = False,
    expect_markers: Optional[List[str]] = None,
    stop_on_match: bool = True,
    extra_iso: Optional[Path] = None,
    log_path: Optional[Path] = None,
    grace_after_match_s: float = 2.0,
) -> QemuRunResult:
    """Boot a raw GPT USB .img inside QEMU with fresh per-run UEFI NVRAM vars."""
    norm_arch = normalize_arch(arch)
    usb_path = Path(usb_img).resolve()
    if not usb_path.exists():
        raise FileNotFoundError(f"USB image not found: {usb_path}")

    env = discover_host_env()
    fw_info = env["firmware"][norm_arch]  # type: ignore[index]
    if secure_boot and fw_info.get("secboot_code"):
        code_fd = fw_info["secboot_code"]
        vars_src = fw_info.get("secboot_vars") or fw_info.get("vars")
    else:
        code_fd = fw_info.get("code")
        vars_src = fw_info.get("vars")
    if not code_fd:
        raise FileNotFoundError(f"Missing UEFI firmware CODE image for {norm_arch}")

    markers = list(expect_markers or [])
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"lineboot_qemu_{norm_arch}_"))
    vars_copy: Optional[Path] = None
    if vars_src:
        vars_copy = tmp_dir / Path(vars_src).name
        shutil.copyfile(str(vars_src), str(vars_copy))

    out_log = Path(log_path) if log_path is not None else None
    if out_log is not None:
        out_log.parent.mkdir(parents=True, exist_ok=True)

    cmd = _build_qemu_command(
        norm_arch=norm_arch,
        usb_img=usb_path,
        code_fd=str(code_fd),
        vars_copy=vars_copy,
        display=display,
        ram_mb=ram_mb,
        cpus=cpus,
        kvm_ok=bool(env.get("kvm_available")),
        extra_iso=Path(extra_iso).resolve() if extra_iso else None,
    )

    t0 = time.monotonic()
    raw_chunks: List[str] = []
    chunks_lock = threading.Lock()
    timed_out = False
    exit_code: Optional[int] = None

    try:
        if display == "interactive":
            proc = subprocess.run(cmd)
            elapsed = time.monotonic() - t0
            return QemuRunResult(
                arch=norm_arch,
                usb_img=usb_path,
                command=cmd,
                elapsed_s=elapsed,
                exit_code=proc.returncode,
                timed_out=False,
                matched_markers=[],
                missing_markers=markers,
                log_path=out_log,
            )

        if display == "vnc":
            print(f"[QEMU] VNC listening on 127.0.0.1:5901 (arch={norm_arch}, img={usb_path})")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )

        def _reader() -> None:
            assert proc.stdout is not None
            while True:
                data = proc.stdout.read(4096)
                if not data:
                    break
                text = data.decode("utf-8", errors="replace")
                with chunks_lock:
                    raw_chunks.append(text)
                if display == "vnc":
                    print(text, end="", flush=True)

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()

        matched_at: Optional[float] = None
        while proc.poll() is None:
            now = time.monotonic()
            if (now - t0) >= timeout_s:
                timed_out = True
                break
            if markers and stop_on_match:
                with chunks_lock:
                    joined = "".join(raw_chunks)
                clean = strip_ansi(joined)
                if all(m in clean for m in markers):
                    if matched_at is None:
                        matched_at = now
                    elif (now - matched_at) >= grace_after_match_s:
                        break
            time.sleep(0.2)

        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        reader_thread.join(timeout=2)
        exit_code = proc.returncode

        with chunks_lock:
            raw_out = "".join(raw_chunks)
        clean_out = strip_ansi(raw_out)
        if out_log is not None:
            out_log.write_text(raw_out, encoding="utf-8", errors="replace")

        matched = [m for m in markers if m in clean_out]
        missing = [m for m in markers if m not in clean_out]
        return QemuRunResult(
            arch=norm_arch,
            usb_img=usb_path,
            command=cmd,
            elapsed_s=time.monotonic() - t0,
            exit_code=exit_code,
            timed_out=timed_out and bool(missing or not markers),
            matched_markers=matched,
            missing_markers=missing,
            raw_output=raw_out,
            clean_output=clean_out,
            log_path=out_log,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
