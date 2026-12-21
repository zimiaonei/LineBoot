from __future__ import annotations

import gzip
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from lineboot.core.fat_reader import StreamFatReader
from lineboot.core.models import (
    CpuArch,
    PartitionDiagRecord,
    TailWriteMode,
    UsbDiagReport,
)
from lineboot.core.platform.base import DiskBackend

GRUBENV_SIZE = 1024
GRUBENV_HEADER = "# GRUB Environment Block\n"
VENTOY_LOG_DIR = "LINEBOOT_LOGS"
VENTOY_MARKER = ".lineboot_usb"
GRUBENV_REL = "EFI/BOOT/lineboot.env"
OVERLAY_REL = "EFI/BOOT/lb-diag.cpio.gz"

_HEADER_BEGIN = "# BEGIN LINEBOOT BOOTLOG HEADER"
_HEADER_END = "# END LINEBOOT BOOTLOG HEADER"
_FALLBACK_BEGIN = "# BEGIN LINEBOOT FALLBACK MENU"
_FALLBACK_END = "# END LINEBOOT FALLBACK MENU"
_LOG_PREFIX = "boot_error_"


def _safe_env_value(val: str) -> str:
    return re.sub(r"[\r\n]", " ", str(val or "")).strip()[:200]


def _safe_marker_id(part_name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", (part_name or "PART").upper())
    return cleaned[:24] or "PART"


def build_grubenv_bytes(variables: Dict[str, str]) -> bytes:
    """Build an exact 1024-byte GRUB2 environment block (LF only, #-padded)."""
    parts = [GRUBENV_HEADER]
    for key, val in variables.items():
        clean_k = re.sub(r"[^A-Za-z0-9_]", "_", str(key))
        clean_v = _safe_env_value(val)
        parts.append(f"{clean_k}={clean_v}\n")
    raw = "".join(parts).encode("utf-8")
    if len(raw) > GRUBENV_SIZE:
        raise ValueError(f"GRUB environment block exceeds {GRUBENV_SIZE} bytes ({len(raw)})")
    return raw + (b"#" * (GRUBENV_SIZE - len(raw)))


def parse_grubenv_bytes(raw: bytes) -> Dict[str, str]:
    """Parse a GRUB2 environment block into a key->value dict."""
    text = (raw or b"").decode("utf-8", errors="ignore")
    out: Dict[str, str] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key:
            out[key] = val.strip()
    return out


def _cpio_pad4(n: int) -> bytes:
    rem = n % 4
    return b"\x00" * (4 - rem) if rem else b""


def build_cpio_newc(entries: List[Tuple[str, bytes, int]]) -> bytes:
    """Build an SVR4 portable 'newc' (070701) CPIO archive in pure Python."""
    out = bytearray()
    ino = 1
    for name, data, mode in entries:
        clean_name = name.replace("\\", "/").strip("/")
        name_bytes = clean_name.encode("utf-8") + b"\x00"
        filesize = 0 if (mode & 0o170000) == 0o040000 else len(data)
        payload = b"" if filesize == 0 else data
        nlink = 2 if (mode & 0o170000) == 0o040000 else 1
        header = (
            "070701"
            f"{ino:08x}"
            f"{mode:08x}"
            f"{0:08x}"
            f"{0:08x}"
            f"{nlink:08x}"
            f"{0:08x}"
            f"{filesize:08x}"
            f"{0:08x}"
            f"{0:08x}"
            f"{0:08x}"
            f"{0:08x}"
            f"{len(name_bytes):08x}"
            f"{0:08x}"
        ).encode("ascii")
        out.extend(header)
        out.extend(name_bytes)
        out.extend(_cpio_pad4(len(header) + len(name_bytes)))
        if filesize > 0:
            out.extend(payload)
            out.extend(_cpio_pad4(filesize))
        ino += 1

    # TRAILER!!! terminator
    trailer = b"TRAILER!!!\x00"
    t_hdr = (
        "070701"
        f"{0:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{1:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{0:08x}"
        f"{len(trailer):08x}"
        f"{0:08x}"
    ).encode("ascii")
    out.extend(t_hdr)
    out.extend(trailer)
    out.extend(_cpio_pad4(len(t_hdr) + len(trailer)))

    # Pad to 512-byte block boundary
    rem = len(out) % 512
    if rem:
        out.extend(b"\x00" * (512 - rem))
    return bytes(out)


def parse_cpio_newc(raw: bytes) -> Dict[str, Tuple[bytes, int]]:
    """Parse an SVR4 'newc' (070701) CPIO archive into name -> (content, mode)."""
    pos = 0
    total = len(raw)
    result: Dict[str, Tuple[bytes, int]] = {}
    while pos + 110 <= total:
        magic = raw[pos : pos + 6]
        if magic != b"070701":
            raise ValueError(f"Invalid CPIO newc magic at offset {pos}: {magic!r}")
        mode = int(raw[pos + 14 : pos + 22].decode("ascii"), 16)
        filesize = int(raw[pos + 54 : pos + 62].decode("ascii"), 16)
        namesize = int(raw[pos + 94 : pos + 102].decode("ascii"), 16)
        pos += 110
        name_raw = raw[pos : pos + namesize]
        name = name_raw.rstrip(b"\x00").decode("utf-8", errors="replace")
        pos += namesize
        rem = (110 + namesize) % 4
        if rem:
            pos += 4 - rem
        if name == "TRAILER!!!":
            break
        data = raw[pos : pos + filesize]
        pos += filesize
        rem_d = filesize % 4
        if rem_d:
            pos += 4 - rem_d
        result[name] = (data, mode)
    return result


def _build_collector_shell_script(marker_filename: str, part_name: str, hook_source: str) -> bytes:
    script = f"""#!/bin/sh
# LineBoot automatic initramfs/kernel boot-failure log collector ({hook_source})
LB_MARKER="{marker_filename}"
LB_PART="{part_name}"
LB_VMARKER="{VENTOY_MARKER}"
LB_LOGDIR="{VENTOY_LOG_DIR}"
LB_MNT="/tmp/lineboot_log_mnt"

mkdir -p "$LB_MNT" 2>/dev/null || true

write_diag_file() {{
    target_root="$1"
    mkdir -p "$target_root/$LB_LOGDIR" 2>/dev/null || return 1
    idx=1
    while [ -f "$target_root/$LB_LOGDIR/{_LOG_PREFIX}${{idx}}.log" ] && [ "$idx" -lt 100 ]; do
        idx=$((idx + 1))
    done
    out="$target_root/$LB_LOGDIR/{_LOG_PREFIX}${{idx}}.log"
    {{
        echo "=== LineBoot Boot Failure Diagnostic Log ==="
        echo "Hook: {hook_source}"
        echo "Partition: $LB_PART"
        echo "Date: $(date 2>/dev/null || echo unknown)"
        echo "Reason: ${{1:-initramfs_panic_or_emergency}}"
        echo ""
        echo "--- uname -a ---"
        uname -a 2>/dev/null || true
        echo ""
        echo "--- /proc/cmdline ---"
        cat /proc/cmdline 2>/dev/null || true
        echo ""
        echo "--- /proc/partitions ---"
        cat /proc/partitions 2>/dev/null || true
        echo ""
        echo "--- blkid ---"
        command -v blkid >/dev/null 2>&1 && blkid 2>/dev/null || true
        echo ""
        echo "--- dmesg (last 200 lines) ---"
        if command -v dmesg >/dev/null 2>&1; then
            dmesg 2>/dev/null | tail -n 200 || dmesg 2>/dev/null || true
        fi
        if [ -f /casper.log ]; then
            echo ""
            echo "--- /casper.log ---"
            tail -n 120 /casper.log 2>/dev/null || cat /casper.log 2>/dev/null || true
        fi
        if [ -f /run/initramfs/rdsosreport.txt ]; then
            echo ""
            echo "--- /run/initramfs/rdsosreport.txt (tail 150) ---"
            tail -n 150 /run/initramfs/rdsosreport.txt 2>/dev/null || true
        fi
    }} > "$out" 2>/dev/null || return 1
    sync 2>/dev/null || true
    echo "[LineBoot] Diagnostic log saved to $LB_LOGDIR/{_LOG_PREFIX}${{idx}}.log"
    return 0
}}

lb_saved=0
for dev in /dev/sd[a-z][0-9]* /dev/nvme[0-9]*n[0-9]*p[0-9]* /dev/mmcblk[0-9]*p[0-9]* /dev/vd[a-z][0-9]*; do
    [ -b "$dev" ] || continue
    for fstype in vfat exfat ntfs auto; do
        if mount -t "$fstype" -o rw "$dev" "$LB_MNT" 2>/dev/null; then
            if [ -f "$LB_MNT/$LB_LOGDIR/$LB_VMARKER" ] || [ -f "$LB_MNT/EFI/BOOT/$LB_MARKER" ]; then
                if write_diag_file "$LB_MNT" "${{1:-initramfs_panic}}"; then
                    lb_saved=1
                fi
            fi
            umount "$LB_MNT" 2>/dev/null || true
            [ "$lb_saved" -eq 1 ] && break 2
            break
        fi
    done
done

rmdir "$LB_MNT" 2>/dev/null || true
exit 0
"""
    return script.replace("\r\n", "\n").encode("utf-8")


def build_initrd_diag_overlay(marker_filename: str, part_name: str) -> bytes:
    """Build gzip-compressed pure-Python newc CPIO overlay with panic/emergency hooks."""
    dir_mode = 0o040755
    file_mode = 0o100755
    dirs = [
        "scripts",
        "scripts/panic",
        "usr",
        "usr/lib",
        "usr/lib/dracut",
        "usr/lib/dracut/hooks",
        "usr/lib/dracut/hooks/emergency",
    ]
    entries: List[Tuple[str, bytes, int]] = [(d, b"", dir_mode) for d in dirs]
    entries.append(
        (
            "scripts/panic/99lineboot_log",
            _build_collector_shell_script(marker_filename, part_name, "initramfs-tools/panic"),
            file_mode,
        )
    )
    entries.append(
        (
            "usr/lib/dracut/hooks/emergency/99-lineboot-log.sh",
            _build_collector_shell_script(marker_filename, part_name, "dracut-usr/emergency"),
            file_mode,
        )
    )
    cpio_raw = build_cpio_newc(entries)
    return gzip.compress(cpio_raw, mtime=0)


def _find_grub_cfgs(boot_dir: Path) -> List[Path]:
    candidates = [
        boot_dir / "EFI" / "BOOT" / "grub.cfg",
        boot_dir / "efi" / "boot" / "grub.cfg",
        boot_dir / "boot" / "grub" / "grub.cfg",
    ]
    seen = set()
    found: List[Path] = []
    for c in candidates:
        if c.exists() and c.is_file():
            k = str(c.resolve()).lower()
            if k not in seen:
                seen.add(k)
                found.append(c)
    return found


def _find_child_dir_ci(parent: Path, name: str) -> Optional[Path]:
    if not parent.exists() or not parent.is_dir():
        return None
    target_low = name.lower()
    for child in parent.iterdir():
        if child.is_dir() and child.name.lower() == target_low:
            return child
    return None


def detect_grub_loadenv_support(boot_dir: Path) -> Tuple[bool, bool]:
    """Return (can_save_env, has_loadenv_mod) for the GRUB binaries/modules in boot_dir."""
    root = Path(boot_dir)
    boot_sub = _find_child_dir_ci(root, "boot")
    grub_dir = _find_child_dir_ci(boot_sub, "grub") if boot_sub is not None else None
    if grub_dir is not None:
        for item in grub_dir.rglob("*"):
            if item.is_file() and item.name.lower() == "loadenv.mod":
                return True, True

    efi_dir = _find_child_dir_ci(root, "EFI")
    efi_boot = _find_child_dir_ci(efi_dir, "BOOT") if efi_dir is not None else None
    real_efi_count = 0
    if efi_boot is not None:
        for item in efi_boot.iterdir():
            if not item.is_file() or not item.name.lower().endswith(".efi"):
                continue
            try:
                if item.stat().st_size < 65536:
                    continue
                blob = item.read_bytes()
            except OSError:
                continue
            if blob[:2] != b"MZ":
                continue
            real_efi_count += 1
            if b"save_env" in blob:
                return True, False
    if real_efi_count > 0:
        return False, False
    return True, True


def _build_grub_header_block(
    marker_filename: str,
    can_save_env: bool = True,
    has_loadenv_mod: bool = True,
) -> str:
    if not can_save_env:
        return "\n".join(
            [
                _HEADER_BEGIN,
                "# GRUB binary has no save_env; skipping grubenv writes",
                _HEADER_END,
                "",
            ]
        )
    lines = [_HEADER_BEGIN]
    if has_loadenv_mod:
        lines.append("insmod loadenv")
    lines.extend(
        [
            f'search --no-floppy --set=lb_env_dev --file "/EFI/BOOT/{marker_filename}"',
            "if [ -n \"$lb_env_dev\" ]; then",
            f"    set lb_env=\"($lb_env_dev)/{GRUBENV_REL}\"",
            "    set lb_status=grub_entered",
            "    set lb_cpu=$grub_cpu",
            "    set lb_plat=$grub_platform",
            "    set lb_cmdpath=$cmdpath",
            "    save_env -f $lb_env lb_status lb_cpu lb_plat lb_cmdpath",
            "fi",
            _HEADER_END,
            "",
        ]
    )
    return "\n".join(lines)


def _instrument_grub_cfg_text(
    text: str,
    marker_filename: str,
    orig_rel_path: str,
    add_overlay: bool,
    can_save_env: bool = True,
    has_loadenv_mod: bool = True,
) -> str:
    # Remove any previous injected header / fallback block for idempotency
    hdr_re = re.compile(re.escape(_HEADER_BEGIN) + r".*?" + re.escape(_HEADER_END) + r"\n?", re.DOTALL)
    fb_re = re.compile(re.escape(_FALLBACK_BEGIN) + r".*?" + re.escape(_FALLBACK_END) + r"\n?", re.DOTALL)
    body = hdr_re.sub("", text)
    body = fb_re.sub("", body)

    # Preserve existing # BEGIN LINEBOOT CHAINLOAD block verbatim
    chain_begin = "# BEGIN LINEBOOT CHAINLOAD"
    chain_end = "# END LINEBOOT CHAINLOAD"
    chain_re = re.compile(re.escape(chain_begin) + r".*?" + re.escape(chain_end) + r"\n?", re.DOTALL)
    chain_match = chain_re.search(body)
    chain_block = chain_match.group(0) if chain_match else ""
    if chain_match:
        body = chain_re.sub("", body)

    new_lines: List[str] = []
    linux_re = re.compile(r"^(\s*)(linuxefi|linux)(\s+.+)$")
    initrd_re = re.compile(r"^(\s*)(initrdefi|initrd)(\s+.+)$")
    already_instrumented_tag = "# LB_INSTRUMENTED"

    for line in body.splitlines():
        if already_instrumented_tag in line:
            new_lines.append(line)
            continue
        stripped = line.strip()
        if stripped.startswith("#"):
            new_lines.append(line)
            continue
        lm = linux_re.match(line)
        if lm and "if ! " not in line:
            indent, cmd, rest = lm.group(1), lm.group(2), lm.group(3)
            if can_save_env:
                new_lines.append(
                    f"{indent}if [ -n \"$lb_env\" ]; then set lb_status=loading_kernel; save_env -f $lb_env lb_status; fi {already_instrumented_tag}"
                )
            new_lines.append(f"{indent}if ! {cmd}{rest}; then {already_instrumented_tag}")
            if can_save_env:
                new_lines.append(
                    f"{indent}    if [ -n \"$lb_env\" ]; then set lb_status=err_kernel_failed; save_env -f $lb_env lb_status; fi {already_instrumented_tag}"
                )
            new_lines.append(
                f'{indent}    echo "[LineBoot] Kernel load failed (continuing in 10s)..." {already_instrumented_tag}'
            )
            new_lines.append(f"{indent}    sleep 10 {already_instrumented_tag}")
            new_lines.append(f"{indent}fi {already_instrumented_tag}")
            continue
        im = initrd_re.match(line)
        if im and "if ! " not in line:
            indent, cmd, rest = im.group(1), im.group(2), im.group(3)
            if add_overlay and f"/{OVERLAY_REL}" not in rest:
                rest = f"{rest} /{OVERLAY_REL}"
            new_lines.append(f"{indent}if ! {cmd}{rest}; then {already_instrumented_tag}")
            if can_save_env:
                new_lines.append(
                    f"{indent}    if [ -n \"$lb_env\" ]; then set lb_status=err_initrd_failed; save_env -f $lb_env lb_status; fi {already_instrumented_tag}"
                )
            new_lines.append(
                f'{indent}    echo "[LineBoot] Initrd load failed (continuing in 10s)..." {already_instrumented_tag}'
            )
            new_lines.append(f"{indent}    sleep 10 {already_instrumented_tag}")
            if can_save_env:
                new_lines.append(f"{indent}else {already_instrumented_tag}")
                new_lines.append(
                    f"{indent}    if [ -n \"$lb_env\" ]; then set lb_status=kernel_handed_off; save_env -f $lb_env lb_status; fi {already_instrumented_tag}"
                )
            new_lines.append(f"{indent}fi {already_instrumented_tag}")
            continue
        new_lines.append(line)

    fallback_block = "\n".join(
        [
            "",
            _FALLBACK_BEGIN,
            'menuentry "[LineBoot] Original Boot (No Diagnostics)" {',
            f"    configfile {orig_rel_path}",
            "}",
            _FALLBACK_END,
            "",
        ]
    )

    assembled = (
        _build_grub_header_block(
            marker_filename,
            can_save_env=can_save_env,
            has_loadenv_mod=has_loadenv_mod,
        )
        + "\n".join(new_lines).rstrip()
        + "\n"
        + fallback_block
    )
    if chain_block:
        assembled += "\n" + chain_block
    return assembled


def install_tail_boot_logging(
    boot_dir: Path,
    part_name: str,
    arch: CpuArch,
    mode: TailWriteMode,
    iso_volume_label: str = "",
    enable_initrd_overlay: bool = True,
    fallback_kernel_path: Optional[str] = None,
) -> Path:
    """Install 1024-byte grubenv, marker, optional CPIO overlay, and instrumented grub.cfg."""
    boot_dir = Path(boot_dir)
    efi_boot_dir = boot_dir / "EFI" / "BOOT"
    efi_boot_dir.mkdir(parents=True, exist_ok=True)

    can_save_env, has_loadenv_mod = detect_grub_loadenv_support(boot_dir)

    safe_id = _safe_marker_id(part_name)
    marker_name = f".lb_marker_{safe_id}"
    (efi_boot_dir / marker_name).write_text(f"{part_name}\n", encoding="utf-8")

    env_path = boot_dir / GRUBENV_REL
    env_bytes = build_grubenv_bytes(
        {
            "lb_status": "never_booted",
            "lb_part": safe_id,
            "lb_arch": arch.value,
            "lb_mode": mode.value,
            "lb_save_env": "ok" if can_save_env else "unsupported",
        }
    )
    env_path.write_bytes(env_bytes)

    if enable_initrd_overlay and mode == TailWriteMode.FAT32_EXTRACT:
        overlay_path = boot_dir / OVERLAY_REL
        overlay_path.write_bytes(build_initrd_diag_overlay(marker_name, part_name))
        for cfg in _find_grub_cfgs(boot_dir):
            orig = cfg.with_suffix(cfg.suffix + ".orig")
            if not orig.exists():
                orig.write_text(cfg.read_text(encoding="utf-8", errors="replace"), encoding="utf-8", newline="\n")
            orig_rel = "/" + orig.relative_to(boot_dir).as_posix()
            cur_text = cfg.read_text(encoding="utf-8", errors="replace")
            if "# LB_INSTRUMENTED" not in cur_text:
                new_text = _instrument_grub_cfg_text(
                    cur_text,
                    marker_name,
                    orig_rel,
                    add_overlay=True,
                    can_save_env=can_save_env,
                    has_loadenv_mod=has_loadenv_mod,
                )
                cfg.write_text(new_text, encoding="utf-8", newline="\n")
            else:
                # Still re-apply header/fallback idempotently without double-wrapping lines
                hdr_re = re.compile(re.escape(_HEADER_BEGIN) + r".*?" + re.escape(_HEADER_END) + r"\n?", re.DOTALL)
                stripped_hdr = hdr_re.sub("", cur_text)
                cfg.write_text(
                    _build_grub_header_block(
                        marker_name,
                        can_save_env=can_save_env,
                        has_loadenv_mod=has_loadenv_mod,
                    )
                    + stripped_hdr,
                    encoding="utf-8",
                    newline="\n",
                )
    elif mode == TailWriteMode.SPLIT_BOOT_RAW_ISO:
        from lineboot.core.fat32_tools import write_split_boot_stub_grub_cfg

        write_split_boot_stub_grub_cfg(
            boot_dir,
            iso_volume_label,
            fallback_kernel_path=fallback_kernel_path,
            marker_filename=marker_name,
            enable_save_env=can_save_env,
            has_loadenv_mod=has_loadenv_mod,
        )
    return env_path


def seed_ventoy_log_dir(ventoy_root: Path) -> Path:
    """Create LINEBOOT_LOGS/, marker file, and README.txt on Ventoy Partition 1."""
    log_dir = Path(ventoy_root) / VENTOY_LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    marker = log_dir / VENTOY_MARKER
    marker.write_text("LineBoot diagnostic log target\n", encoding="utf-8")
    readme = log_dir / "README.txt"
    readme.write_text(
        "LineBoot 自动引导报错日志目录。\n"
        "当目标机器尝试引导失败时，诊断日志会自动写入此目录。\n"
        "请勿删除 .lineboot_usb 标记文件；插回电脑后可在 LineBoot「故障诊断」页查看。\n",
        encoding="utf-8",
    )
    return log_dir


_LOG_SIGNATURES: List[Tuple[str, str, List[str]]] = [
    (
        r"unable to find a medium containing a live file system",
        "引导后找不到系统镜像介质（live file system）",
        [
            "优先将 U 盘插到机箱后置原生 USB 2.0 接口（黑色口），避免前置面板/扩展坞。",
            "检查目标镜像是否被杀毒或拷盘中断损坏；尝试在 LineBoot 中改用「双区原盘直写」模式。",
        ],
    ),
    (
        r"squashfs error|squashfs.*failed|unable to read",
        "系统镜像核心文件 filesystem.squashfs 读取失败",
        [
            "U 盘读取报错或镜像本身损坏，请重新校验源 ISO 的 SHA-256。",
            "更换更稳定的 U 盘或降低 USB 接口速率（改插 USB 2.0 口）。",
        ],
    ),
    (
        r"xhci_hcd|device descriptor read|usb.*reset",
        "USB 控制器枚举/供电异常（xHCI 复位）",
        [
            "拔掉其他无关 USB 外设，直接插在主板后置 USB 2.0 接口。",
            "国产龙芯/华为整机可在 BIOS 中检查 USB 3.0 / XHCI Hand-off 兼容性选项。",
        ],
    ),
    (
        r"dracut-initqueue.*timeout|could not boot",
        "Dracut 初始化队列超时，未能挂载安装源",
        [
            "确认镜像卷标未被截断或改名；大于 4GB 镜像请使用「双区原盘」方案。",
            "将 U 盘换到后置原生 USB 2.0 接口后重试。",
        ],
    ),
    (
        r"bad shim signature|verification failed|secure boot",
        "Secure Boot 安全启动拦截",
        [
            "若出现「Verification failed: (0x1A) Security Violation」/「Perform MOK management」，属于 Ventoy 首次证书信任流程（每台电脑只需 1 次）：按回车选 OK → Enroll key from disk → VTOYEFI → ENROLL_THIS_KEY_IN_MOKMANAGER.cer → Continue → Yes → Reboot。",
            "或者直接进入目标主机 BIOS/UEFI 设置，将 Secure Boot（安全启动）改为 Disabled 并保存重启，再选 Partition 2 进入。",
            "确认使用的是该平台官方原版签名 ISO 镜像。",
        ],
    ),
    (
        r"out of memory|oom-killer|killed process",
        "引导阶段内存不足（OOM）",
        [
            "检查目标机器内存条容量与识别状态，安装 Live 环境建议 ≥ 4GB 内存。",
        ],
    ),
    (
        r"acpi error|acpi.*bios error|acpi_os_acquire",
        "ACPI 固件表报错",
        [
            "若系统卡死在黑屏，可尝试在启动菜单按 E 在 linux 行末尾追加 acpi=off 或升级主板固件。",
        ],
    ),
    (
        r"drm.*error|amdgpu.*fail|nouveau.*fail|radeon.*fail",
        "显卡 DRM 驱动初始化失败",
        [
            "尝试在 GRUB 启动菜单按 E，在 linux 行末尾追加 nomodeset 参数进入安装界面。",
        ],
    ),
]


def _match_log_signatures(combined_text: str) -> Optional[Tuple[str, List[str]]]:
    low = combined_text.lower()
    for pattern, title, advice in _LOG_SIGNATURES:
        if re.search(pattern, low):
            return title, list(advice)
    return None


def diagnose_partition_record(
    part_index: int,
    part_name: str,
    env_vars: Dict[str, str],
    log_files: Dict[str, str],
) -> PartitionDiagRecord:
    status = env_vars.get("lb_status", "").strip()
    cpu = env_vars.get("lb_cpu", "")
    plat = env_vars.get("lb_plat", "")
    arch_note = f"（{cpu}/{plat}）" if cpu or plat else ""

    if log_files:
        merged = "\n".join(log_files.values())
        matched = _match_log_signatures(merged)
        if matched is not None:
            m_title, m_advice = matched
            return PartitionDiagRecord(
                part_index=part_index,
                part_name=part_name,
                env_vars=dict(env_vars),
                log_files=dict(log_files),
                stage=status or "initramfs_error",
                severity="error",
                title=f"捕获内核/Initramfs 报错：{m_title}",
                advice=m_advice,
            )
        return PartitionDiagRecord(
            part_index=part_index,
            part_name=part_name,
            env_vars=dict(env_vars),
            log_files=dict(log_files),
            stage=status or "initramfs_error",
            severity="error",
            title=f"捕获 {len(log_files)} 份启动异常日志，请查看原始日志详情",
            advice=[
                "请展开下方原始日志查看 dmesg 末尾报错，或点击「导出报告」发送给技术支持。",
            ],
        )

    if status == "err_iso_not_found":
        return PartitionDiagRecord(
            part_index=part_index,
            part_name=part_name,
            env_vars=dict(env_vars),
            log_files={},
            stage=status,
            severity="error",
            title=f"GRUB 未能定位到原盘 ISO9660 数据分区{arch_note}",
            advice=[
                "检查紧随其后的原盘 ISO 分区是否完整写入，必要时重新混刷该 U 盘。",
                "若目标主机 BIOS 对大容量 U 盘高位 LBA 兼容性差，可换较小容量 U 盘或插后置 USB 2.0 口。",
            ],
        )
    if status == "err_kernel_failed":
        return PartitionDiagRecord(
            part_index=part_index,
            part_name=part_name,
            env_vars=dict(env_vars),
            log_files={},
            stage=status,
            severity="error",
            title=f"GRUB 加载内核 (vmlinuz) 失败{arch_note}",
            advice=[
                "检查源 ISO 镜像是否完整、以及内核路径与架构是否匹配目标芯片。",
                "若开启了 Secure Boot，请先在 BIOS 中关闭安全启动。",
            ],
        )
    if status == "err_initrd_failed":
        return PartitionDiagRecord(
            part_index=part_index,
            part_name=part_name,
            env_vars=dict(env_vars),
            log_files={},
            stage=status,
            severity="error",
            title=f"GRUB 加载初始化内存盘 (initrd) 失败{arch_note}",
            advice=[
                "尝试选择引导菜单中的「[LineBoot] Original Boot (No Diagnostics)」排除叠加包兼容性问题。",
                "检查目标盘是否空间充足且写入完整。",
            ],
        )
    if status == "kernel_handed_off":
        return PartitionDiagRecord(
            part_index=part_index,
            part_name=part_name,
            env_vars=dict(env_vars),
            log_files={},
            stage=status,
            severity="warn",
            title=f"已成功交接给 Linux 内核，但未收到报错日志{arch_note}",
            advice=[
                "若卡在黑屏/Logo：尝试在 GRUB 按 E 追加 nomodeset 或 acpi=off。",
                "若已正常进入桌面/安装界面，则说明该分区引导正常。",
            ],
        )
    if status in ("grub_entered", "searching_iso", "iso_grub_loaded", "loading_kernel"):
        return PartitionDiagRecord(
            part_index=part_index,
            part_name=part_name,
            env_vars=dict(env_vars),
            log_files={},
            stage=status,
            severity="warn",
            title=f"曾进入 GRUB（停留在 {status}）{arch_note}",
            advice=[
                "目标机已成功执行到引导菜单阶段，但未完成内核移交；可能是菜单选择超时、手动断电或固件 USB 驱动卡顿。",
                "建议插到机箱后置 USB 2.0 接口重测。",
            ],
        )
    if status == "never_booted":
        advice = [
            "若尚未拿去装机，属于正常初始状态；若开机进不去，说明卡在 BIOS/UEFI 阶段：",
            "① 普通 / 兆芯 x86 电脑请在启动菜单选 Partition 2（VTOYEFI），不要选 Partition 1（数据区）或非 x86 的末尾独立分区；",
            "② 若选 Partition 2 出现蓝屏「Verification failed: (0x1A) Security Violation」，请录入 VTOYEFI/ENROLL_THIS_KEY_IN_MOKMANAGER.cer 证书，或在 BIOS 中关闭 Secure Boot（安全启动）；",
            "③ 龙芯 3A5000+ (loongarch64) / 华为麒麟 (arm64) 请在对应真机手动选择该镜像所在的末尾独立 Partition 分区号，并确认已插机箱后置原生 USB 2.0 接口。",
        ]
        if env_vars.get("lb_save_env") == "unsupported":
            advice.append(
                "注：该镜像内置的 GRUB 二进制不包含 save_env / loadenv 模块，因此不会更新 GRUB 阶段遥测状态（不影响正常引导）。"
            )
        return PartitionDiagRecord(
            part_index=part_index,
            part_name=part_name,
            env_vars=dict(env_vars),
            log_files={},
            stage="never_booted",
            severity="info",
            title="尚未收到引导记录（未进入该分区 GRUB）",
            advice=advice,
        )
    return PartitionDiagRecord(
        part_index=part_index,
        part_name=part_name,
        env_vars=dict(env_vars),
        log_files={},
        stage="no_telemetry",
        severity="info",
        title="该分区未启用 LineBoot 自动日志（可能是旧版制作或非 FAT32 分区）",
        advice=["可在设置中开启「引导报错自动记录」后重新混刷。"],
    )


def _read_log_dir(root_dir: Path) -> Dict[str, str]:
    logs: Dict[str, str] = {}
    ld = root_dir / VENTOY_LOG_DIR
    if not ld.exists() or not ld.is_dir():
        return logs
    for fp in sorted(ld.glob("*.log")):
        try:
            logs[fp.name] = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return logs


def collect_usb_diagnostics(backend: DiskBackend, disk_id: str) -> UsbDiagReport:
    disk = backend.get_disk_info(disk_id)
    ventoy_logs: Dict[str, str] = {}
    part_records: List[PartitionDiagRecord] = []

    for part in sorted(disk.partitions, key=lambda x: x.index):
        if part.index == 1:
            try:
                mp = backend.mount_partition(disk_id, 1)
                try:
                    ventoy_logs.update(_read_log_dir(mp))
                finally:
                    backend.unmount_partition(disk_id, 1, mp)
            except Exception:
                pass
            continue
        if part.index == 2:
            continue

        # Tail partition: try mounting FAT32/ESP safely; ignore raw Linux/ISO9660 partitions
        if "0FC63DAF" in (part.type_guid or "").upper():
            continue
        env_vars: Dict[str, str] = {}
        p_logs: Dict[str, str] = {}
        raw_ok = False
        try:
            with backend.open_partition_raw_reader(disk_id, part.index) as raw_fp:
                reader = StreamFatReader(raw_fp)
                raw_ok = True
                env_raw = reader.read_path(GRUBENV_REL, max_bytes=4096)
                if env_raw:
                    env_vars = parse_grubenv_bytes(env_raw)
                for name, is_dir, sc, sz in sorted(reader.list_dir(VENTOY_LOG_DIR), key=lambda x: x[0]):
                    if not is_dir and name.lower().endswith(".log"):
                        blob = reader._read_chain(sc, max_size=sz) if sz > 0 else b""
                        p_logs[name] = blob.decode("utf-8", errors="replace")
        except Exception:
            raw_ok = False
        if not raw_ok:
            try:
                mp = backend.mount_partition(disk_id, part.index)
                try:
                    env_file = mp / GRUBENV_REL
                    if env_file.exists():
                        env_vars = parse_grubenv_bytes(env_file.read_bytes())
                    p_logs = _read_log_dir(mp)
                finally:
                    backend.unmount_partition(disk_id, part.index, mp)
            except Exception:
                continue
        if env_vars or p_logs:
            part_records.append(diagnose_partition_record(part.index, part.name or f"Part{part.index}", env_vars, p_logs))

    # Build top-level summary
    if ventoy_logs and not any(r.log_files for r in part_records):
        merged = "\n".join(ventoy_logs.values())
        matched = _match_log_signatures(merged)
        if matched is not None:
            summary_sev, summary_title, summary_adv = "error", matched[0], matched[1]
        else:
            summary_sev = "error"
            summary_title = f"在 Ventoy 主区检测到 {len(ventoy_logs)} 份启动报错日志"
            summary_adv = ["请查看下方原始日志或导出报告分析具体原因。"]
    elif any(r.severity == "error" for r in part_records):
        first_err = next(r for r in part_records if r.severity == "error")
        summary_sev = "error"
        summary_title = f"分区 {first_err.part_index} ({first_err.part_name})：{first_err.title}"
        summary_adv = list(first_err.advice)
    elif any(r.severity == "warn" for r in part_records):
        first_w = next(r for r in part_records if r.severity == "warn")
        summary_sev = "warn"
        summary_title = f"分区 {first_w.part_index} ({first_w.part_name})：{first_w.title}"
        summary_adv = list(first_w.advice)
    elif part_records:
        summary_sev = "info"
        summary_title = "未检测到引导报错日志（各分区处于就绪/未引导状态）"
        summary_adv = list(part_records[0].advice)
    else:
        summary_sev = "info"
        summary_title = "未在该 U 盘上发现 LineBoot 自动日志数据"
        summary_adv = ["确认该盘由 LineBoot 制作且在设置中开启了「引导报错自动记录」。"]

    return UsbDiagReport(
        disk=disk,
        partition_records=part_records,
        ventoy_logs=ventoy_logs,
        summary_severity=summary_sev,
        summary_title=summary_title,
        summary_advice=summary_adv,
    )


def clear_usb_boot_logs(backend: DiskBackend, disk_id: str) -> int:
    """Clear LINEBOOT_LOGS/*.log on Partition 1 & tail ESPs and reset lineboot.env to never_booted."""
    disk = backend.get_disk_info(disk_id)
    cleared = 0
    for part in sorted(disk.partitions, key=lambda x: x.index):
        if part.index == 2:
            continue
        if part.index >= 3 and "0FC63DAF" in (part.type_guid or "").upper():
            continue
        try:
            mp = backend.mount_partition(disk_id, part.index)
            try:
                ld = mp / VENTOY_LOG_DIR
                if ld.exists() and ld.is_dir():
                    for fp in list(ld.glob("*.log")):
                        try:
                            fp.unlink()
                            cleared += 1
                        except OSError:
                            pass
                if part.index >= 3:
                    env_file = mp / GRUBENV_REL
                    if env_file.exists():
                        old_vars = parse_grubenv_bytes(env_file.read_bytes())
                        reset_vars = {
                            "lb_status": "never_booted",
                            "lb_part": old_vars.get("lb_part", _safe_marker_id(part.name)),
                            "lb_arch": old_vars.get("lb_arch", "unknown"),
                            "lb_mode": old_vars.get("lb_mode", "unknown"),
                        }
                        env_file.write_bytes(build_grubenv_bytes(reset_vars))
                        cleared += 1
            finally:
                backend.unmount_partition(disk_id, part.index, mp)
        except Exception:
            continue
    return cleared


def format_diag_report_text(report: UsbDiagReport) -> str:
    lines = [
        "=== LineBoot 启动故障诊断报告 ===",
        f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"设备: {report.disk.model} ({report.disk.device_path})",
        f"总结论: [{report.summary_severity.upper()}] {report.summary_title}",
    ]
    if report.summary_advice:
        lines.append("建议:")
        for adv in report.summary_advice:
            lines.append(f"  - {adv}")
    lines.append("")
    for rec in report.partition_records:
        lines.append(f"--- 分区 {rec.part_index}: {rec.part_name} ---")
        lines.append(f"状态: {rec.stage} | [{rec.severity.upper()}] {rec.title}")
        for k, v in rec.env_vars.items():
            lines.append(f"  {k} = {v}")
        for adv in rec.advice:
            lines.append(f"  建议: {adv}")
        for fname, content in rec.log_files.items():
            lines.append(f"\n[日志 {fname}]\n{content.strip()}\n")
    if report.ventoy_logs:
        lines.append("--- Ventoy 主区 LINEBOOT_LOGS ---")
        for fname, content in report.ventoy_logs.items():
            lines.append(f"\n[主区日志 {fname}]\n{content.strip()}\n")
    return "\n".join(lines) + "\n"
