from __future__ import annotations

import io
import re
import struct
from pathlib import Path
from typing import Dict, Optional

import pycdlib

from lineboot.core.fat_reader import build_minimal_fat16_image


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


def _build_iso(
    out_path: Path,
    volume_id: str,
    files: Dict[str, bytes],
    eltorito_efi_files: Optional[Dict[str, bytes]] = None,
) -> Path:
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09", vol_ident=volume_id[:32])

    created_iso_dirs = {"/"}
    dir_map: Dict[str, str] = {"": "/"}

    def ensure_dir(rel_dir: str) -> str:
        if rel_dir in dir_map:
            return dir_map[rel_dir]
        parts = rel_dir.split("/")
        cur_rel = ""
        cur_iso = "/"
        for idx, part in enumerate(parts):
            nxt_rel = f"{cur_rel}/{part}" if cur_rel else part
            if nxt_rel in dir_map:
                cur_rel = nxt_rel
                cur_iso = dir_map[nxt_rel]
                continue
            seg = _iso_ident(part, is_dir=True)
            candidate = (cur_iso.rstrip("/") + "/" + seg) if cur_iso != "/" else "/" + seg
            counter = 1
            while candidate in created_iso_dirs:
                seg_try = f"{seg[:24]}_{counter}"
                candidate = (cur_iso.rstrip("/") + "/" + seg_try) if cur_iso != "/" else "/" + seg_try
                counter += 1
            created_iso_dirs.add(candidate)
            iso.add_directory(iso_path=candidate, rr_name=part)
            dir_map[nxt_rel] = candidate
            cur_rel = nxt_rel
            cur_iso = candidate
        return cur_iso

    used_iso_files = set()
    for rel_path, content in files.items():
        clean = rel_path.replace("\\", "/").strip("/")
        if "/" in clean:
            parent_rel, fname = clean.rsplit("/", 1)
            parent_iso = ensure_dir(parent_rel)
        else:
            parent_iso, fname = "/", clean
        f_ident = _iso_ident(fname, is_dir=False)
        f_iso = (parent_iso.rstrip("/") + "/" + f_ident) if parent_iso != "/" else "/" + f_ident
        idx = 1
        while f_iso in used_iso_files:
            base_part = f_ident.split(".", 1)[0][:12]
            ext_part = f_ident.split(".", 1)[1] if "." in f_ident else "DAT;1"
            f_iso = (parent_iso.rstrip("/") + f"/{base_part}_{idx}.{ext_part}")
            idx += 1
        used_iso_files.add(f_iso)
        iso.add_fp(io.BytesIO(content), len(content), iso_path=f_iso, rr_name=fname)

    if eltorito_efi_files is not None:
        fat_blob = build_minimal_fat16_image(eltorito_efi_files, volume_label="EFIBOOT")
        ensure_dir("boot")
        boot_iso_dir = dir_map["boot"]
        efiboot_iso_path = boot_iso_dir.rstrip("/") + "/EFIBOOT.IMG;1"
        bootcat_iso_path = boot_iso_dir.rstrip("/") + "/BOOT.CAT;1"
        iso.add_fp(io.BytesIO(fat_blob), len(fat_blob), iso_path=efiboot_iso_path, rr_name="efiboot.img")
        iso.add_eltorito(
            efiboot_iso_path,
            bootcatfile=bootcat_iso_path,
            rr_bootcatname="boot.cat",
            efi=True,
            media_name="noemul",
            boot_load_size=0,
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    iso.write(str(out_path))
    iso.close()
    return out_path


def make_kylin_loongarch_iso(out_path: Path, volume_id: str = "Kylin-Desktop-V10-SP1-LA64", extra_bytes: int = 0) -> Path:
    grub_cfg = (
        "set timeout=5\n"
        f'menuentry "Install Kylin LA64" {{\n'
        f"    linux /casper/vmlinuz boot=casper CDLABEL={volume_id} quiet splash --\n"
        "    initrd /casper/initrd.lz\n"
        "}\n"
    ).encode("utf-8")
    files = {
        "EFI/BOOT/BOOTLOONGARCH64.EFI": b"MZ" + b"LA64-EFI-STUB" * 32,
        "EFI/BOOT/grub.cfg": grub_cfg,
        "boot/grub/grub.cfg": grub_cfg,
        "casper/vmlinuz": b"VMLINUZ-LA64" * 64,
        "casper/initrd.lz": b"INITRD-LA64" * 64,
        "casper/filesystem.squashfs": b"SQUASH" * 64 + (b"\x00" * extra_bytes),
    }
    return _build_iso(out_path, volume_id, files)


def make_kylin_arm64_iso(out_path: Path, volume_id: str = "Kylin-Desktop-V10-ARM64") -> Path:
    grub_cfg = (
        "set timeout=5\n"
        'menuentry "Install Kylin ARM64" {\n'
        f"    linux /casper/vmlinuz boot=casper LABEL={volume_id} quiet --\n"
        "    initrd /casper/initrd.img\n"
        "}\n"
    ).encode("utf-8")
    files = {
        "EFI/BOOT/BOOTAA64.EFI": b"MZ" + b"ARM64-EFI-STUB" * 32,
        "EFI/BOOT/grub.cfg": grub_cfg,
        "boot/grub/grub.cfg": grub_cfg,
        "casper/vmlinuz": b"VMLINUZ-ARM64" * 64,
        "casper/initrd.img": b"INITRD-ARM64" * 64,
        "casper/filesystem.squashfs": b"SQUASH-ARM64" * 64,
    }
    return _build_iso(out_path, volume_id, files)


def make_windows_x64_iso(out_path: Path, volume_id: str = "CCCOMA_X64FRE_ZH-CN") -> Path:
    files = {
        "EFI/BOOT/BOOTX64.EFI": b"MZ" + b"WIN-EFI-STUB" * 32,
        "efi/microsoft/boot/bcd": b"REGF-BCD-STUB" * 16,
        "sources/install.wim": b"MSWIM" * 128,
    }
    return _build_iso(out_path, volume_id, files)


def make_zhaoxin_linux_x64_iso(out_path: Path, volume_id: str = "Kylin-V10-X86_64") -> Path:
    grub_cfg = b'menuentry "Install Kylin x86_64" { linux /casper/vmlinuz boot=casper -- }\n'
    files = {
        "EFI/BOOT/BOOTX64.EFI": b"MZ" + b"X64-EFI-STUB" * 32,
        "EFI/BOOT/grub.cfg": grub_cfg,
        "casper/vmlinuz": b"VMLINUZ-X64" * 32,
        "casper/filesystem.squashfs": b"SQUASH-X64" * 32,
    }
    return _build_iso(out_path, volume_id, files)


def make_eltorito_only_la64_iso(out_path: Path, volume_id: str = "LA64-ELTORITO-ONLY") -> Path:
    files = {
        "casper/vmlinuz": b"VMLINUZ-ET-LA64" * 32,
        "casper/filesystem.squashfs": b"SQUASH-ET-LA64" * 32,
    }
    efi_files = {
        "EFI/BOOT/BOOTLOONGARCH64.EFI": b"MZ" + b"ET-LA64-EFI-PAYLOAD" * 16,
        "EFI/BOOT/grub.cfg": b'menuentry "ET LA64" { linux /casper/vmlinuz -- }\n',
    }
    return _build_iso(out_path, volume_id, files, eltorito_efi_files=efi_files)


def make_single_partition_fat_img(out_path: Path, with_arm64_efi: bool = True) -> Path:
    files = {"README.TXT": b"single partition img"}
    if with_arm64_efi:
        files["EFI/BOOT/BOOTAA64.EFI"] = b"MZ" + b"IMG-ARM64" * 8
    blob = build_minimal_fat16_image(files, volume_label="RAWPART")
    out_path.write_bytes(blob)
    return out_path


def make_whole_disk_gpt_img(out_path: Path) -> Path:
    buf = bytearray(128 * 1024)
    buf[510:512] = b"\x55\xAA"
    # Protective MBR entry type 0xEE
    buf[446 + 4] = 0xEE
    struct.pack_into("<I", buf, 446 + 8, 1)
    struct.pack_into("<I", buf, 446 + 12, 255)
    # GPT signature at LBA 1
    buf[512:520] = b"EFI PART"
    out_path.write_bytes(bytes(buf))
    return out_path


def make_whole_disk_mbr_img(out_path: Path) -> Path:
    buf = bytearray(64 * 1024)
    buf[446 + 4] = 0x83  # Linux partition type
    struct.pack_into("<I", buf, 446 + 8, 2048)
    struct.pack_into("<I", buf, 446 + 12, 65536)
    buf[510:512] = b"\x55\xAA"
    out_path.write_bytes(bytes(buf))
    return out_path
