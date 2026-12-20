from __future__ import annotations

import io
import os
import struct
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import pycdlib

from lineboot.core.fat_reader import extract_fat_image, list_fat_image_files
from lineboot.core.models import CpuArch, IsoInfo, Zone

GPT_TYPE_BASIC_DATA = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"
GPT_TYPE_ESP = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
GPT_TYPE_LINUX_FS = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"

_LOONGARCH_EFI_NAMES = (
    "bootloongarch64.efi",
    "bootloongarch.efi",
    "grubloongarch64.efi",
)
_ARM64_EFI_NAMES = ("bootaa64.efi", "grubaa64.efi")
_X86_64_EFI_NAMES = ("bootx64.efi", "grubx64.efi")
_ISO_EXTRACT_BLOCK = 8 * 1024 * 1024


class UnsupportedImageError(ValueError):
    """Raised when an input image is unsupported (e.g., whole-disk nested .img)."""


def _strip_iso_version(name: str) -> str:
    if ";" in name:
        name = name.split(";", 1)[0]
    if name.endswith("."):
        name = name[:-1]
    return name


def _is_within_dir(target: Path, root: Path, allow_equal: bool = False) -> bool:
    t_norm = os.path.normcase(str(target.resolve()))
    r_norm = os.path.normcase(str(root.resolve()))
    try:
        if os.path.commonpath([r_norm, t_norm]) != r_norm:
            return False
    except ValueError:
        return False
    return True if allow_equal else (t_norm != r_norm)


def _validate_safe_iso_rel_path(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        raise ValueError(f"Unsafe path traversal in ISO: {rel_path!r}")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"Unsafe path traversal in ISO: {rel_path!r}")
    return "/".join(parts)


def _detect_arch_from_efi_paths(efi_paths: List[str]) -> CpuArch:
    lower_basenames = {p.replace("\\", "/").rsplit("/", 1)[-1].lower() for p in efi_paths}
    if any(name in lower_basenames for name in _LOONGARCH_EFI_NAMES):
        return CpuArch.LOONGARCH64
    if any(name in lower_basenames for name in _ARM64_EFI_NAMES):
        return CpuArch.ARM64
    if any(name in lower_basenames for name in _X86_64_EFI_NAMES):
        return CpuArch.X86_64
    return CpuArch.UNKNOWN


def _is_iso_symlink(child) -> bool:
    fn = getattr(child, "is_symlink", None)
    return bool(fn()) if callable(fn) else False


def _is_iso_regular_file(child) -> bool:
    fn = getattr(child, "is_file", None)
    return bool(fn()) if callable(fn) else (not child.is_dir())


def _record_extent_info(child, log_block_size: int) -> Tuple[int, bool]:
    size = child.get_data_length()
    if size <= 0:
        return 0, False
    if getattr(child, "inode", None) is None:
        return 0, False
    try:
        ext_loc = int(child.extent_location())
        file_flags = int(getattr(child, "file_flags", 0) or 0)
        unit_sz = int(getattr(child, "file_unit_size", 0) or 0)
        gap_sz = int(getattr(child, "interleave_gap_size", 0) or 0)
    except Exception:
        return 0, False
    can_direct = (
        ext_loc > 0
        and (file_flags & 0x80) == 0
        and unit_sz == 0
        and gap_sz == 0
    )
    return (ext_loc * log_block_size) if can_direct else 0, can_direct


def _iter_iso_entries_with_extents(
    iso: pycdlib.PyCdlib,
) -> Tuple[str, List[Tuple[str, str, int, int, bool]]]:
    """Walk ISO DirectoryRecord.children directly (O(N)) and expose extent offsets for sequential reads."""
    if iso.has_rock_ridge():
        mode = "rr_path"
    elif iso.has_joliet():
        mode = "joliet_path"
    else:
        mode = "iso_path"

    pvd = getattr(iso, "pvd", None)
    lbs_attr = getattr(pvd, "log_block_size", 2048) if pvd is not None else 2048
    log_block_size = int(lbs_attr() if callable(lbs_attr) else lbs_attr) or 2048

    entries: List[Tuple[str, str, int, int, bool]] = []
    seen_disp: Dict[str, int] = {}

    def _append_file(src_path: str, rel_disp: str, child) -> None:
        size = child.get_data_length()
        if size > 0 and getattr(child, "inode", None) is None:
            return
        ext_off, can_direct = _record_extent_info(child, log_block_size)
        key = rel_disp.lower()
        if key in seen_disp:
            # Multi-extent / duplicate display path: disable direct extent shortcut for safety
            prev_idx = seen_disp[key]
            p_src, p_rel, p_sz, _p_ext, _p_dir = entries[prev_idx]
            entries[prev_idx] = (p_src, p_rel, p_sz, 0, False)
            can_direct = False
            ext_off = 0
        else:
            seen_disp[key] = len(entries)
        entries.append((src_path, rel_disp, size, ext_off, can_direct))

    def _get_children(dir_rec, cur_path: str):
        ch = getattr(dir_rec, "children", None)
        if ch is not None:
            return ch
        return iso.list_children(**{mode: cur_path})

    def walk_rr(dir_rec, cur_rr_dir: str, cur_disp_dir: str) -> None:
        for child in _get_children(dir_rec, cur_rr_dir):
            if child.is_dot() or child.is_dotdot() or _is_iso_symlink(child):
                continue
            disp_name = _strip_iso_version(child.file_identifier().decode("ascii", errors="ignore"))
            if child.rock_ridge is not None:
                rr_name = child.rock_ridge.name()
                if isinstance(rr_name, bytes):
                    disp_name = rr_name.decode("utf-8", errors="replace")
                elif isinstance(rr_name, str) and rr_name:
                    disp_name = rr_name
            if not disp_name:
                continue
            child_rr_path = (cur_rr_dir.rstrip("/") + "/" + disp_name) if cur_rr_dir != "/" else "/" + disp_name
            rel_disp = f"{cur_disp_dir}/{disp_name}" if cur_disp_dir else disp_name
            if child.is_dir():
                walk_rr(child, child_rr_path, rel_disp)
            elif _is_iso_regular_file(child):
                _append_file(child_rr_path, rel_disp, child)

    def walk_joliet(dir_rec, cur_j_dir: str, cur_disp_dir: str) -> None:
        for child in _get_children(dir_rec, cur_j_dir):
            if child.is_dot() or child.is_dotdot() or _is_iso_symlink(child):
                continue
            raw_name = child.file_identifier()
            name = raw_name.decode("utf-16-be", errors="replace") if isinstance(raw_name, bytes) else str(raw_name)
            name = _strip_iso_version(name)
            if not name:
                continue
            j_path = (cur_j_dir.rstrip("/") + "/" + name) if cur_j_dir != "/" else "/" + name
            rel_disp = f"{cur_disp_dir}/{name}" if cur_disp_dir else name
            if child.is_dir():
                walk_joliet(child, j_path, rel_disp)
            elif _is_iso_regular_file(child):
                _append_file(j_path, rel_disp, child)

    def walk_iso(dir_rec, cur_iso_dir: str, cur_disp_dir: str) -> None:
        for child in _get_children(dir_rec, cur_iso_dir):
            if child.is_dot() or child.is_dotdot() or _is_iso_symlink(child):
                continue
            raw_iso_ident = child.file_identifier().decode("ascii", errors="ignore")
            child_iso_path = (cur_iso_dir.rstrip("/") + "/" + raw_iso_ident) if cur_iso_dir != "/" else "/" + raw_iso_ident
            disp_name = _strip_iso_version(raw_iso_ident)
            rel_disp = f"{cur_disp_dir}/{disp_name}" if cur_disp_dir else disp_name
            if child.is_dir():
                walk_iso(child, child_iso_path, rel_disp)
            elif _is_iso_regular_file(child):
                _append_file(child_iso_path, rel_disp, child)

    try:
        root_rec = iso.get_record(**{mode: "/"})
    except Exception:
        root_rec = None

    if mode == "rr_path":
        walk_rr(root_rec, "/", "")
    elif mode == "joliet_path":
        walk_joliet(root_rec, "/", "")
    else:
        walk_iso(root_rec, "/", "")
    return mode, entries


def _iter_iso_entries(iso: pycdlib.PyCdlib) -> Tuple[str, List[Tuple[str, str, int]]]:
    """Return (mode_kw, [(iso_path, display_rel_path, size_bytes), ...]) for all regular files."""
    mode, full = _iter_iso_entries_with_extents(iso)
    return mode, [(sp, dr, sz) for sp, dr, sz, _ext, _cd in full]


def _read_eltorito_efi_images(iso: pycdlib.PyCdlib) -> List[bytes]:
    """Read embedded El Torito boot image blobs that look like EFI/FAT images."""
    images: List[bytes] = []
    catalog = getattr(iso, "eltorito_boot_catalog", None)
    if catalog is None:
        return images

    boot_entries = []
    if getattr(catalog, "initial_entry", None) is not None:
        boot_entries.append((catalog.initial_entry, False))
    for section in getattr(catalog, "sections", []):
        is_efi = getattr(section, "platform_id", 0) == 0xEF
        for entry in getattr(section, "section_entries", []):
            boot_entries.append((entry, is_efi))
    for entry in getattr(catalog, "standalone_entries", []):
        boot_entries.append((entry, False))

    total_iso_size = None
    pvd = getattr(iso, "pvd", None)
    if pvd is not None:
        lbs = getattr(pvd, "log_block_size", 2048)
        lbs_val = lbs() if callable(lbs) else lbs
        sp = getattr(pvd, "space_size", 0)
        sp_val = sp() if callable(sp) else sp
        if lbs_val and sp_val:
            total_iso_size = sp_val * lbs_val

    fp = getattr(iso, "_cdfp", None) or getattr(iso, "_fp", None)
    if fp is None:
        return images

    seen_lbas = set()
    for entry, is_efi_section in boot_entries:
        get_rba = getattr(entry, "get_rba", None)
        lba = get_rba() if callable(get_rba) else getattr(entry, "load_rba", 0)
        if not lba or lba in seen_lbas:
            continue
        sec_cnt = getattr(entry, "sector_count", 0)
        seen_lbas.add(lba)
        # El Torito sector_count is in 512-byte virtual sectors; 0 or 1 means full image/auto.
        byte_len = sec_cnt * 512 if sec_cnt > 1 else 0
        pos = fp.tell()
        try:
            fp.seek(lba * 2048)
            header = fp.read(512)
            if len(header) < 512:
                continue
            is_fat = (
                b"FAT12" in header[54:62]
                or b"FAT16" in header[54:62]
                or b"FAT32" in header[82:90]
                or (header[510:512] == b"\x55\xAA" and is_efi_section)
            )
            if not is_fat:
                continue
            bps = struct.unpack_from("<H", header, 11)[0]
            tot16 = struct.unpack_from("<H", header, 19)[0]
            tot32 = struct.unpack_from("<I", header, 32)[0]
            tot_sec = tot16 if tot16 != 0 else tot32
            if bps in (512, 1024, 2048, 4096) and tot_sec > 0:
                read_len = min(tot_sec * bps, 64 * 1024 * 1024)
            elif byte_len > 0:
                read_len = min(byte_len, 64 * 1024 * 1024)
            else:
                read_len = 16 * 1024 * 1024
            if total_iso_size is not None:
                read_len = min(read_len, max(0, total_iso_size - lba * 2048))
            fp.seek(lba * 2048)
            blob = fp.read(read_len)
            if len(blob) >= 512:
                images.append(blob)
        finally:
            fp.seek(pos)
    return images


def _is_fat_vbr(sec0: bytes) -> bool:
    if len(sec0) < 512 or sec0[510:512] != b"\x55\xAA":
        return False
    return (
        b"FAT12" in sec0[54:62]
        or b"FAT16" in sec0[54:62]
        or b"FAT32" in sec0[82:90]
    )


def _inspect_img_file(path: Path) -> IsoInfo:
    size = path.stat().st_size
    with path.open("rb") as fp:
        head = fp.read(65536)
    if len(head) < 1024:
        raise UnsupportedImageError("镜像文件过小或已损坏，无法识别")

    # Detect whole-disk GPT
    if head[512:520] == b"EFI PART":
        raise UnsupportedImageError("暂不支持嵌套多分区整盘 .img，请使用 .iso 镜像")

    # Detect whole-disk MBR (must NOT be a FAT VBR)
    is_fat = _is_fat_vbr(head[:512])
    if not is_fat and head[510:512] == b"\x55\xAA":
        part_table = head[446:510]
        has_nonzero_entry = any(
            part_table[i + 4] != 0 and struct.unpack_from("<I", part_table, i + 12)[0] > 0
            for i in range(0, 64, 16)
        )
        if has_nonzero_entry:
            raise UnsupportedImageError("暂不支持嵌套多分区整盘 .img，请使用 .iso 镜像")

    arch = CpuArch.UNKNOWN
    efi_files: List[str] = []
    has_efi = False
    gpt_type = GPT_TYPE_LINUX_FS
    vol_label = path.stem[:32]

    if is_fat:
        gpt_type = GPT_TYPE_BASIC_DATA
        # Try reading small/medium FAT image directory tree for EFI detection
        if size <= 128 * 1024 * 1024:
            try:
                raw_img = path.read_bytes()
                files = list_fat_image_files(raw_img)
                efi_files = [f for f in files if f.lower().startswith("efi/")]
                if efi_files:
                    has_efi = True
                    gpt_type = GPT_TYPE_ESP
                    arch = _detect_arch_from_efi_paths(efi_files)
            except Exception:
                pass
    elif len(head) >= 1082 and struct.unpack_from("<H", head, 1080)[0] == 0xEF53:
        gpt_type = GPT_TYPE_LINUX_FS
    elif len(head) >= 0x8006 and head[0x8001:0x8006] == b"CD001":
        gpt_type = GPT_TYPE_LINUX_FS

    return IsoInfo(
        path=path,
        filename=path.name,
        total_size=size,
        max_file_size=size,
        volume_label=vol_label,
        arch=arch,
        is_img=True,
        is_windows_iso=False,
        has_efi_dir=has_efi,
        efi_in_eltorito=False,
        efi_boot_files=efi_files,
        grub_cfg_paths=[],
        has_casper=False,
        kernel_hint_path=None,
        default_zone=Zone.TAIL,
        zone=Zone.TAIL,
        allow_zone_switch=False,
        img_gpt_type_guid=gpt_type,
    )


def inspect_image(path: Path) -> IsoInfo:
    """Inspect an .iso or single-partition .img image without extracting it."""
    path = Path(path)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Image not found: {path}")
    if path.suffix.lower() == ".img":
        return _inspect_img_file(path)

    total_size = path.stat().st_size
    iso = pycdlib.PyCdlib()
    iso.open(str(path))
    try:
        raw_vol_id = iso.pvd.volume_identifier
        if isinstance(raw_vol_id, bytes):
            vol_label = raw_vol_id.decode("utf-8", errors="ignore").strip()
        else:
            vol_label = str(raw_vol_id).strip()

        _mode, entries = _iter_iso_entries(iso)
        max_file_size = 0
        efi_files: List[str] = []
        grub_cfgs: List[str] = []
        has_casper = False
        kernel_hint: Optional[str] = None
        is_windows = False

        for _iso_path, disp_rel, size in entries:
            if size > max_file_size:
                max_file_size = size
            low = disp_rel.lower()
            if low.startswith("efi/boot/") or (low.startswith("efi/") and low.endswith(".efi")):
                efi_files.append(disp_rel)
            if low.endswith("grub.cfg"):
                grub_cfgs.append(disp_rel)
            if low.startswith("casper/"):
                has_casper = True
            if kernel_hint is None and (
                low == "casper/vmlinuz"
                or low == "casper/vmlinuz.efi"
                or low == "isolinux/vmlinuz"
                or low == "images/pxeboot/vmlinuz"
                or (low.startswith("boot/") and "vmlinuz" in low)
            ):
                kernel_hint = "/" + disp_rel
            if low in (
                "sources/install.wim",
                "sources/install.esd",
                "efi/microsoft/boot/bcd",
            ):
                is_windows = True

        has_efi_dir = bool(efi_files)
        arch = _detect_arch_from_efi_paths(efi_files)
        efi_in_eltorito = False

        if not has_efi_dir or arch == CpuArch.UNKNOWN:
            for blob in _read_eltorito_efi_images(iso):
                try:
                    fat_files = list_fat_image_files(blob)
                except Exception:
                    continue
                fat_efi = [f for f in fat_files if f.lower().startswith("efi/")]
                if fat_efi:
                    detected = _detect_arch_from_efi_paths(fat_efi)
                    if not has_efi_dir:
                        efi_in_eltorito = True
                        efi_files = fat_efi
                    if detected != CpuArch.UNKNOWN:
                        arch = detected
                        efi_in_eltorito = True if not has_efi_dir else efi_in_eltorito
                        break

        if is_windows and arch == CpuArch.UNKNOWN:
            arch = CpuArch.X86_64

        if arch in (CpuArch.LOONGARCH64, CpuArch.ARM64) and not is_windows:
            default_zone = Zone.TAIL
        else:
            default_zone = Zone.VENTOY

        allow_zone_switch = not is_windows

        return IsoInfo(
            path=path,
            filename=path.name,
            total_size=total_size,
            max_file_size=max_file_size,
            volume_label=vol_label,
            arch=arch,
            is_img=False,
            is_windows_iso=is_windows,
            has_efi_dir=has_efi_dir,
            efi_in_eltorito=efi_in_eltorito,
            efi_boot_files=sorted(set(efi_files)),
            grub_cfg_paths=sorted(set(grub_cfgs)),
            has_casper=has_casper,
            kernel_hint_path=kernel_hint,
            default_zone=default_zone,
            zone=default_zone,
            allow_zone_switch=allow_zone_switch,
            img_gpt_type_guid=None,
        )
    finally:
        iso.close()


def extract_iso_to_dir(
    iso_path: Path,
    dest_dir: Path,
    only_prefixes: Optional[List[str]] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_event=None,
) -> int:
    """Extract ISO contents (or matching prefixes) safely into dest_dir."""
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    norm_prefixes = (
        [p.replace("\\", "/").strip("/").lower() for p in only_prefixes]
        if only_prefixes
        else None
    )

    iso = pycdlib.PyCdlib()
    iso.open(str(iso_path))
    try:
        mode, entries = _iter_iso_entries_with_extents(iso)
        selected: List[Tuple[str, str, int, int, bool]] = []
        for src_path, disp_rel, size, ext_off, can_direct in entries:
            safe_rel = _validate_safe_iso_rel_path(disp_rel)
            if norm_prefixes is not None:
                low = safe_rel.lower()
                if not any(low == pf or low.startswith(pf + "/") for pf in norm_prefixes):
                    continue
            selected.append((src_path, safe_rel, size, ext_off, can_direct))

        # Sort by physical ISO extent offset ascending for sequential reads
        selected.sort(key=lambda t: (t[3] if t[4] else (1 << 62)))

        total_bytes = sum(sz for _sp, _sr, sz, _eo, _cd in selected)
        done_bytes = 0
        last_emit = 0.0
        buf = bytearray(_ISO_EXTRACT_BLOCK)
        mv = memoryview(buf)
        with Path(iso_path).open("rb") as raw_fp:
            for src_path, safe_rel, size, ext_off, can_direct in selected:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("任务已取消")
                target = (dest_root / safe_rel).resolve()
                if not _is_within_dir(target, dest_root, allow_equal=False):
                    raise ValueError(f"Unsafe extraction target outside dest_dir: {safe_rel!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                if size == 0:
                    with target.open("wb"):
                        pass
                    if progress_cb is not None:
                        now = time.monotonic()
                        if (now - last_emit) >= 0.05 or done_bytes >= total_bytes:
                            progress_cb(done_bytes, total_bytes)
                            last_emit = now
                    continue
                if can_direct and ext_off > 0:
                    written = 0
                    raw_fp.seek(ext_off)
                    with target.open("wb") as out_fp:
                        while written < size:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("任务已取消")
                            want = min(_ISO_EXTRACT_BLOCK, size - written)
                            n = raw_fp.readinto(mv[:want])
                            if not n:
                                break
                            out_fp.write(mv[:n])
                            written += n
                            done_bytes += n
                            if progress_cb is not None:
                                now = time.monotonic()
                                if (now - last_emit) >= 0.05 or done_bytes >= total_bytes:
                                    progress_cb(done_bytes, total_bytes)
                                    last_emit = now
                    if written != size:
                        raise RuntimeError(f"ISO 解压字节数不匹配: {safe_rel} ({written} != {size})")
                    continue
                skip_symlink = False
                try:
                    with target.open("wb") as out_fp:
                        iso.get_file_from_iso_fp(
                            out_fp,
                            blocksize=_ISO_EXTRACT_BLOCK,
                            **{mode: src_path},
                        )
                except pycdlib.pycdlibexception.PyCdlibInvalidInput as exc:
                    if "symlink" in str(exc).lower():
                        skip_symlink = True
                    else:
                        raise
                if skip_symlink:
                    if target.exists():
                        target.unlink()
                    continue
                done_bytes += target.stat().st_size
                if progress_cb is not None:
                    now = time.monotonic()
                    if (now - last_emit) >= 0.05 or done_bytes >= total_bytes:
                        progress_cb(done_bytes, total_bytes)
                        last_emit = now
        if progress_cb is not None:
            progress_cb(done_bytes, total_bytes)
        return done_bytes
    finally:
        iso.close()


def extract_eltorito_efi(iso_path: Path, dest_dir: Path) -> List[Path]:
    """Extract /EFI/* files from El Torito embedded FAT boot images into dest_dir."""
    iso = pycdlib.PyCdlib()
    iso.open(str(iso_path))
    extracted: List[Path] = []
    try:
        for blob in _read_eltorito_efi_images(iso):
            try:
                files = extract_fat_image(blob, Path(dest_dir), prefix="EFI")
                extracted.extend(files)
            except Exception:
                continue
        return extracted
    finally:
        iso.close()
