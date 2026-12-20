from __future__ import annotations

import os
import random
import re
import struct
from pathlib import Path
from typing import Dict, List, Optional, Tuple


SECTOR_SIZE = 512
_SAFE_SHORT_CHARS = re.compile(r"[^A-Z0-9!#$%&'()\-\@^_`{}~]")


def _lfn_checksum(short_name_11: bytes) -> int:
    s = 0
    for b in short_name_11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def _sanitize_label_11(label: str) -> bytes:
    cleaned = re.sub(r"[^A-Za-z0-9_\- ]", "", label or "NO NAME").upper().strip()
    if not cleaned:
        cleaned = "NO NAME"
    return cleaned[:11].ljust(11).encode("ascii")


def _make_short_name(name: str, used: set) -> bytes:
    upper = name.upper()
    if "." in upper and not upper.startswith("."):
        base, ext = upper.rsplit(".", 1)
    else:
        base, ext = upper, ""
    base_clean = _SAFE_SHORT_CHARS.sub("", base.replace(" ", ""))
    ext_clean = _SAFE_SHORT_CHARS.sub("", ext.replace(" ", ""))[:3]
    if not base_clean:
        base_clean = "FILE"

    candidate_base = base_clean[:8]
    short = candidate_base.ljust(8) + ext_clean.ljust(3)
    if (
        len(base_clean) <= 8
        and len(ext_clean) <= 3
        and base_clean == base
        and ext_clean == ext
        and short not in used
    ):
        used.add(short)
        return short.encode("ascii")

    idx = 1
    while idx < 10000:
        suffix = f"~{idx}"
        prefix = base_clean[: 8 - len(suffix)]
        short = (prefix + suffix).ljust(8) + ext_clean.ljust(3)
        if short not in used:
            used.add(short)
            return short.encode("ascii")
        idx += 1
    raise RuntimeError(f"Unable to allocate FAT 8.3 name for {name!r}")


def _encode_lfn_entries(long_name: str, short_11: bytes) -> List[bytes]:
    encoded = long_name.encode("utf-16le") + b"\x00\x00"
    rem = len(encoded) % 26
    if rem != 0:
        encoded += b"\xFF" * (26 - rem)
    chunks = [encoded[i : i + 26] for i in range(0, len(encoded), 26)]
    chk = _lfn_checksum(short_11)
    entries: List[bytes] = []
    total = len(chunks)
    for idx in range(total - 1, -1, -1):
        seq = idx + 1
        if idx == total - 1:
            seq |= 0x40
        chunk = chunks[idx]
        entry = (
            struct.pack("<B", seq)
            + chunk[0:10]
            + struct.pack("<BBB", 0x0F, 0x00, chk)
            + chunk[10:22]
            + struct.pack("<H", 0)
            + chunk[22:26]
        )
        entries.append(entry)
    return entries


def _pack_dir_entry(short_11: bytes, attr: int, first_cluster: int, file_size: int) -> bytes:
    hi = (first_cluster >> 16) & 0xFFFF
    lo = first_cluster & 0xFFFF
    return struct.pack(
        "<11sBBBHHHHHHHI",
        short_11,
        attr,
        0,
        0,
        0,
        0x5994,  # dummy date 2024-12-20
        0x5994,
        hi,
        0,
        0x5994,
        lo,
        file_size,
    )


def _needs_lfn(name: str, short_11: bytes) -> bool:
    expected = short_11[:8].decode("ascii").rstrip()
    ext = short_11[8:11].decode("ascii").rstrip()
    rebuilt = f"{expected}.{ext}" if ext else expected
    return rebuilt != name


def build_minimal_fat16_image(
    files: Dict[str, bytes],
    volume_label: str = "EFIBOOT",
    size_bytes: int = 2 * 1024 * 1024,
) -> bytes:
    """Build a valid FAT16 image in memory containing the supplied relative paths."""
    if size_bytes < 1024 * 1024:
        size_bytes = 1024 * 1024
    # FAT16 needs >= 4085 clusters. For small EFI images, pick cluster size=1 sector (512B)
    # when image < 16 MiB so cluster count exceeds 4085 safely (2 MiB -> ~4096 sectors).
    if size_bytes < 4 * 1024 * 1024:
        size_bytes = 4 * 1024 * 1024
    total_sectors = size_bytes // SECTOR_SIZE
    bytes_per_sector = SECTOR_SIZE
    sectors_per_cluster = 1 if size_bytes <= 16 * 1024 * 1024 else 4
    reserved_sectors = 1
    num_fats = 2
    root_entries = 512
    root_dir_sectors = (root_entries * 32 + bytes_per_sector - 1) // bytes_per_sector

    # Compute sectors_per_fat iteratively
    est_clusters = (total_sectors - reserved_sectors - root_dir_sectors) // sectors_per_cluster
    sectors_per_fat = max(1, (est_clusters * 2 + bytes_per_sector - 1) // bytes_per_sector)
    data_start_sector = reserved_sectors + num_fats * sectors_per_fat + root_dir_sectors
    data_sectors = total_sectors - data_start_sector
    total_clusters = data_sectors // sectors_per_cluster
    if total_clusters < 4085:
        raise ValueError(f"FAT16 image too small for cluster count ({total_clusters} < 4085)")

    cluster_size = sectors_per_cluster * bytes_per_sector
    buf = bytearray(total_sectors * bytes_per_sector)
    fat: List[int] = [0] * (total_clusters + 2)
    fat[0] = 0xFFF8
    fat[1] = 0xFFFF
    next_cluster = 2

    def alloc_chain(data: bytes) -> int:
        nonlocal next_cluster
        if not data:
            return 0
        needed = (len(data) + cluster_size - 1) // cluster_size
        start = next_cluster
        if start + needed > total_clusters + 2:
            raise ValueError("FAT16 image out of space for supplied files")
        for i in range(needed):
            cur = start + i
            fat[cur] = 0xFFFF if i == needed - 1 else cur + 1
            chunk = data[i * cluster_size : (i + 1) * cluster_size]
            off = (data_start_sector + (cur - 2) * sectors_per_cluster) * bytes_per_sector
            buf[off : off + len(chunk)] = chunk
        next_cluster += needed
        return start

    # Build directory tree
    tree: Dict[str, object] = {}
    for rel_path, content in files.items():
        clean = rel_path.replace("\\", "/").strip("/")
        parts = [p for p in clean.split("/") if p]
        if not parts:
            continue
        node = tree
        for p in parts[:-1]:
            if p not in node or not isinstance(node[p], dict):
                node[p] = {}
            node = node[p]  # type: ignore[assignment]
        node[parts[-1]] = content

    def write_dir(node: Dict[str, object], is_root: bool, parent_cluster: int) -> int:
        raw_entries: List[bytes] = []
        used_short = set()
        if is_root:
            vol_ent = _pack_dir_entry(_sanitize_label_11(volume_label), 0x08, 0, 0)
            raw_entries.append(vol_ent)
        for name, val in node.items():
            short = _make_short_name(name, used_short)
            if isinstance(val, dict):
                sub_cluster = write_dir(val, False, 0)
                if _needs_lfn(name, short):
                    raw_entries.extend(_encode_lfn_entries(name, short))
                raw_entries.append(_pack_dir_entry(short, 0x10, sub_cluster, 0))
            else:
                data = val if isinstance(val, (bytes, bytearray)) else bytes(val)  # type: ignore[arg-type]
                fc = alloc_chain(bytes(data))
                if _needs_lfn(name, short):
                    raw_entries.extend(_encode_lfn_entries(name, short))
                raw_entries.append(_pack_dir_entry(short, 0x20, fc, len(data)))

        if is_root:
            root_off = (reserved_sectors + num_fats * sectors_per_fat) * bytes_per_sector
            blob = b"".join(raw_entries)
            if len(blob) > root_dir_sectors * bytes_per_sector:
                raise ValueError("Root directory overflow in FAT16 image")
            buf[root_off : root_off + len(blob)] = blob
            return 0
        # Reserve cluster first so '.' points to self
        my_cluster = next_cluster
        # Build '.' and '..' entries
        dot = _pack_dir_entry(b".          ", 0x10, my_cluster, 0)
        dotdot = _pack_dir_entry(b"..         ", 0x10, parent_cluster, 0)
        blob = dot + dotdot + b"".join(raw_entries)
        # Allocate using current next_cluster (note: child dirs already allocated above,
        # so we patch '.' after allocation to match actual start cluster)
        actual_start = alloc_chain(b"\x00" * max(cluster_size, len(blob)))
        dot = _pack_dir_entry(b".          ", 0x10, actual_start, 0)
        blob = dot + dotdot + b"".join(raw_entries)
        # Write blob across actual chain
        cur = actual_start
        pos = 0
        while cur < 0xFFF8 and pos < len(blob):
            chunk = blob[pos : pos + cluster_size]
            off = (data_start_sector + (cur - 2) * sectors_per_cluster) * bytes_per_sector
            buf[off : off + len(chunk)] = chunk
            pos += cluster_size
            cur = fat[cur]
        return actual_start

    # Write root and patch '..' pointers for immediate subdirectories
    write_dir(tree, True, 0)

    # Write FAT copies
    fat_bytes = struct.pack(f"<{len(fat)}H", *fat)
    max_fat_bytes = sectors_per_fat * bytes_per_sector
    fat_bytes = fat_bytes[:max_fat_bytes]
    for fidx in range(num_fats):
        foff = (reserved_sectors + fidx * sectors_per_fat) * bytes_per_sector
        buf[foff : foff + len(fat_bytes)] = fat_bytes

    # Write boot sector (BPB)
    bpb = bytearray(512)
    bpb[0:3] = b"\xEB\x3C\x90"
    bpb[3:11] = b"MSDOS5.0"
    struct.pack_into(
        "<HBHBHHBHHHII",
        bpb,
        11,
        bytes_per_sector,
        sectors_per_cluster,
        reserved_sectors,
        num_fats,
        root_entries,
        total_sectors if total_sectors < 65536 else 0,
        0xF8,
        sectors_per_fat,
        32,
        64,
        0,
        0 if total_sectors < 65536 else total_sectors,
    )
    bpb[36] = 0x80
    bpb[38] = 0x29
    struct.pack_into("<I", bpb, 39, 0x20261220)
    bpb[43:54] = _sanitize_label_11(volume_label)
    bpb[54:62] = b"FAT16   "
    bpb[510:512] = b"\x55\xAA"
    buf[0:512] = bpb
    return bytes(buf)


class _FatReader:
    def __init__(self, image_bytes: bytes) -> None:
        if len(image_bytes) < 512:
            raise ValueError("FAT image shorter than 512 bytes")
        self.data = image_bytes
        (
            self.bps,
            self.spc,
            self.reserved,
            self.num_fats,
            self.root_entries,
            tot16,
            _media,
            spf16,
            _spt,
            _heads,
            _hidden,
            tot32,
        ) = struct.unpack_from("<HBHBHHBHHHII", image_bytes, 11)
        if self.bps not in (512, 1024, 2048, 4096) or self.spc == 0 or self.num_fats == 0:
            raise ValueError("Invalid FAT BPB parameters")
        self.total_sectors = tot16 if tot16 != 0 else tot32
        self.root_dir_sectors = (self.root_entries * 32 + self.bps - 1) // self.bps
        if spf16 != 0:
            self.spf = spf16
        else:
            self.spf = struct.unpack_from("<I", image_bytes, 36)[0]
        self.fat_start = self.reserved * self.bps
        self.root_dir_offset = (self.reserved + self.num_fats * self.spf) * self.bps
        self.data_start_sector = self.reserved + self.num_fats * self.spf + self.root_dir_sectors
        data_sectors = self.total_sectors - self.data_start_sector
        self.total_clusters = data_sectors // self.spc
        if self.total_clusters < 4085:
            self.fat_type = 12
        elif self.total_clusters < 65525:
            self.fat_type = 16
        else:
            self.fat_type = 32
        self.root_cluster = struct.unpack_from("<I", image_bytes, 44)[0] if self.fat_type == 32 else 0
        self.cluster_size = self.bps * self.spc

    def _next_cluster(self, cluster: int) -> int:
        if self.fat_type == 12:
            off = self.fat_start + cluster + (cluster // 2)
            if off + 2 > len(self.data):
                return 0xFFF
            val = struct.unpack_from("<H", self.data, off)[0]
            return (val >> 4) if (cluster & 1) else (val & 0x0FFF)
        if self.fat_type == 16:
            off = self.fat_start + cluster * 2
            if off + 2 > len(self.data):
                return 0xFFFF
            return struct.unpack_from("<H", self.data, off)[0]
        off = self.fat_start + cluster * 4
        if off + 4 > len(self.data):
            return 0x0FFFFFFF
        return struct.unpack_from("<I", self.data, off)[0] & 0x0FFFFFFF

    def _is_eoc(self, cluster: int) -> bool:
        if self.fat_type == 12:
            return cluster >= 0xFF8
        if self.fat_type == 16:
            return cluster >= 0xFFF8
        return cluster >= 0x0FFFFFF8

    def _read_chain(self, start_cluster: int, max_size: Optional[int] = None) -> bytes:
        if start_cluster < 2:
            return b""
        out = bytearray()
        cur = start_cluster
        seen = set()
        while cur >= 2 and not self._is_eoc(cur):
            if cur in seen:
                break
            seen.add(cur)
            off = (self.data_start_sector + (cur - 2) * self.spc) * self.bps
            if off >= len(self.data):
                break
            out.extend(self.data[off : off + self.cluster_size])
            if max_size is not None and len(out) >= max_size:
                return bytes(out[:max_size])
            cur = self._next_cluster(cur)
        return bytes(out[:max_size]) if max_size is not None else bytes(out)

    @staticmethod
    def _decode_lfn_chunk(entry: bytes) -> str:
        raw = entry[1:11] + entry[14:26] + entry[28:32]
        text = raw.decode("utf-16le", errors="ignore")
        if "\x00" in text:
            text = text.split("\x00", 1)[0]
        return text

    @staticmethod
    def _decode_short_name(entry: bytes) -> str:
        base = entry[0:8].decode("ascii", errors="ignore").rstrip()
        ext = entry[8:11].decode("ascii", errors="ignore").rstrip()
        return f"{base}.{ext}" if ext else base

    def iter_entries(self) -> List[Tuple[str, bool, int, int]]:
        """Return list of (rel_path, is_dir, start_cluster, size)."""
        results: List[Tuple[str, bool, int, int]] = []

        def walk_dir_bytes(raw_dir: bytes, parent_path: str, depth: int) -> None:
            if depth > 16:
                return
            lfn_parts: Dict[int, str] = {}
            for off in range(0, len(raw_dir) - 31, 32):
                entry = raw_dir[off : off + 32]
                first = entry[0]
                if first == 0x00:
                    break
                if first == 0xE5:
                    lfn_parts.clear()
                    continue
                attr = entry[11]
                if attr == 0x0F:
                    seq = first & 0x3F
                    if first & 0x40:
                        lfn_parts.clear()
                    lfn_parts[seq] = self._decode_lfn_chunk(entry)
                    continue
                if attr & 0x08:  # volume label
                    lfn_parts.clear()
                    continue
                if lfn_parts:
                    name = "".join(lfn_parts[k] for k in sorted(lfn_parts.keys()))
                    lfn_parts.clear()
                else:
                    name = self._decode_short_name(entry)
                if name in (".", "..", ""):
                    continue
                is_dir = bool(attr & 0x10)
                hi = struct.unpack_from("<H", entry, 20)[0]
                lo = struct.unpack_from("<H", entry, 26)[0]
                start_cluster = (hi << 16) | lo if self.fat_type == 32 else lo
                file_size = struct.unpack_from("<I", entry, 28)[0]
                rel = f"{parent_path}/{name}" if parent_path else name
                results.append((rel, is_dir, start_cluster, file_size))
                if is_dir and start_cluster >= 2:
                    sub_raw = self._read_chain(start_cluster)
                    walk_dir_bytes(sub_raw, rel, depth + 1)

        if self.fat_type == 32:
            root_raw = self._read_chain(self.root_cluster)
        else:
            root_end = self.root_dir_offset + self.root_dir_sectors * self.bps
            root_raw = self.data[self.root_dir_offset : root_end]
        walk_dir_bytes(root_raw, "", 0)
        return results

    def read_file(self, start_cluster: int, size: int) -> bytes:
        if size == 0:
            return b""
        return self._read_chain(start_cluster, max_size=size)


class StreamFatReader:
    """Zero-mount streaming FAT12/16/32 reader operating on any seekable binary stream."""

    _FAT_CACHE_BLOCK = 4096

    def __init__(self, stream) -> None:
        self._stream = stream
        self._fat_cache: Dict[int, bytes] = {}
        self._stream.seek(0)
        vbr = self._stream.read(SECTOR_SIZE)
        if len(vbr) < SECTOR_SIZE or vbr[510:512] != b"\x55\xAA":
            raise ValueError("Invalid FAT boot sector signature")
        (
            self.bps,
            self.spc,
            self.reserved,
            self.num_fats,
            self.root_entries,
            tot16,
            _media,
            spf16,
            _spt,
            _heads,
            _hidden,
            tot32,
        ) = struct.unpack_from("<HBHBHHBHHHII", vbr, 11)
        if self.bps not in (512, 1024, 2048, 4096) or self.spc == 0 or self.num_fats == 0:
            raise ValueError("Invalid FAT BPB parameters")
        self.total_sectors = tot16 if tot16 != 0 else tot32
        if self.total_sectors == 0:
            raise ValueError("Invalid FAT total sectors")
        self.root_dir_sectors = (self.root_entries * 32 + self.bps - 1) // self.bps
        if spf16 != 0:
            self.spf = spf16
        else:
            self.spf = struct.unpack_from("<I", vbr, 36)[0]
        if self.spf == 0:
            raise ValueError("Invalid FAT sectors per FAT")
        self.fat_start = self.reserved * self.bps
        self.root_dir_offset = (self.reserved + self.num_fats * self.spf) * self.bps
        self.data_start_sector = self.reserved + self.num_fats * self.spf + self.root_dir_sectors
        data_sectors = self.total_sectors - self.data_start_sector
        if data_sectors <= 0:
            raise ValueError("Invalid FAT data region")
        self.total_clusters = data_sectors // self.spc
        if self.total_clusters < 4085:
            self.fat_type = 12
        elif self.total_clusters < 65525:
            self.fat_type = 16
        else:
            self.fat_type = 32
        self.root_cluster = struct.unpack_from("<I", vbr, 44)[0] if self.fat_type == 32 else 0
        self.cluster_size = self.bps * self.spc
        if self.fat_type == 32:
            serial = struct.unpack_from("<I", vbr, 67)[0]
            raw_lbl = vbr[71:82]
        else:
            serial = struct.unpack_from("<I", vbr, 39)[0]
            raw_lbl = vbr[43:54]
        self.volume_uuid: Optional[str] = (
            f"{(serial >> 16) & 0xFFFF:04X}-{serial & 0xFFFF:04X}" if serial != 0 else None
        )
        self.volume_label: str = raw_lbl.decode("ascii", errors="ignore").strip()

    def _read_at(self, offset: int, length: int) -> bytes:
        if length <= 0 or offset < 0:
            return b""
        aligned_start = (offset // SECTOR_SIZE) * SECTOR_SIZE
        lead = offset - aligned_start
        aligned_len = ((lead + length + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
        self._stream.seek(aligned_start)
        raw = self._stream.read(aligned_len)
        if not raw:
            return b""
        return raw[lead : lead + length]

    def _read_fat_bytes(self, fat_rel_off: int, length: int) -> bytes:
        block_size = self._FAT_CACHE_BLOCK
        out = bytearray()
        pos = fat_rel_off
        end = fat_rel_off + length
        while pos < end:
            blk_idx = pos // block_size
            blk_off = pos % block_size
            cached = self._fat_cache.get(blk_idx)
            if cached is None:
                cached = self._read_at(self.fat_start + blk_idx * block_size, block_size)
                if len(self._fat_cache) < 256:
                    self._fat_cache[blk_idx] = cached
            if not cached or blk_off >= len(cached):
                break
            take = min(end - pos, len(cached) - blk_off)
            out.extend(cached[blk_off : blk_off + take])
            pos += take
        return bytes(out)

    def _next_cluster(self, cluster: int) -> int:
        if self.fat_type == 12:
            raw = self._read_fat_bytes(cluster + (cluster // 2), 2)
            if len(raw) < 2:
                return 0xFFF
            val = struct.unpack_from("<H", raw, 0)[0]
            return (val >> 4) if (cluster & 1) else (val & 0x0FFF)
        if self.fat_type == 16:
            raw = self._read_fat_bytes(cluster * 2, 2)
            if len(raw) < 2:
                return 0xFFFF
            return struct.unpack_from("<H", raw, 0)[0]
        raw = self._read_fat_bytes(cluster * 4, 4)
        if len(raw) < 4:
            return 0x0FFFFFFF
        return struct.unpack_from("<I", raw, 0)[0] & 0x0FFFFFFF

    def _is_eoc(self, cluster: int) -> bool:
        if self.fat_type == 12:
            return cluster >= 0xFF8
        if self.fat_type == 16:
            return cluster >= 0xFFF8
        return cluster >= 0x0FFFFFF8

    def _read_chain(self, start_cluster: int, max_size: Optional[int] = None) -> bytes:
        if start_cluster < 2:
            return b""
        out = bytearray()
        cur = start_cluster
        seen = set()
        while cur >= 2 and not self._is_eoc(cur):
            if cur in seen:
                break
            seen.add(cur)
            off = (self.data_start_sector + (cur - 2) * self.spc) * self.bps
            chunk = self._read_at(off, self.cluster_size)
            if not chunk:
                break
            out.extend(chunk)
            if max_size is not None and len(out) >= max_size:
                return bytes(out[:max_size])
            cur = self._next_cluster(cur)
        return bytes(out[:max_size]) if max_size is not None else bytes(out)

    @staticmethod
    def _parse_dir_entries(raw_dir: bytes) -> List[Tuple[str, bool, int, int]]:
        entries: List[Tuple[str, bool, int, int]] = []
        lfn_parts: Dict[int, str] = {}
        for off in range(0, len(raw_dir) - 31, 32):
            entry = raw_dir[off : off + 32]
            first = entry[0]
            if first == 0x00:
                break
            if first == 0xE5:
                lfn_parts.clear()
                continue
            attr = entry[11]
            if attr == 0x0F:
                seq = first & 0x3F
                if first & 0x40:
                    lfn_parts.clear()
                lfn_parts[seq] = _FatReader._decode_lfn_chunk(entry)
                continue
            if attr & 0x08:  # volume label
                lfn_parts.clear()
                continue
            if lfn_parts:
                name = "".join(lfn_parts[k] for k in sorted(lfn_parts.keys()))
                lfn_parts.clear()
            else:
                name = _FatReader._decode_short_name(entry)
            if name in (".", "..", ""):
                continue
            is_dir = bool(attr & 0x10)
            hi = struct.unpack_from("<H", entry, 20)[0]
            lo = struct.unpack_from("<H", entry, 26)[0]
            start_cluster = (hi << 16) | lo
            file_size = struct.unpack_from("<I", entry, 28)[0]
            entries.append((name, is_dir, start_cluster, file_size))
        return entries

    def _read_root_dir_bytes(self) -> bytes:
        if self.fat_type == 32:
            return self._read_chain(self.root_cluster)
        return self._read_at(self.root_dir_offset, self.root_dir_sectors * self.bps)

    def _fix_cluster(self, start_cluster: int) -> int:
        return start_cluster if self.fat_type == 32 else (start_cluster & 0xFFFF)

    def list_dir(self, rel_dir: str = "") -> List[Tuple[str, bool, int, int]]:
        """List entries in rel_dir case-insensitively without reading unrelated directories."""
        parts = [p for p in (rel_dir or "").replace("\\", "/").split("/") if p]
        raw_dir = self._read_root_dir_bytes()
        entries = self._parse_dir_entries(raw_dir)
        for seg in parts:
            seg_low = seg.lower()
            matched_cluster = 0
            found = False
            for name, is_dir, start_cluster, _sz in entries:
                if is_dir and name.lower() == seg_low:
                    matched_cluster = self._fix_cluster(start_cluster)
                    found = True
                    break
            if not found or matched_cluster < 2:
                return []
            raw_dir = self._read_chain(matched_cluster)
            entries = self._parse_dir_entries(raw_dir)
        return [
            (name, is_dir, self._fix_cluster(sc), sz)
            for name, is_dir, sc, sz in entries
        ]

    def read_path(self, rel_path: str, max_bytes: Optional[int] = None) -> Optional[bytes]:
        """Read a single file by relative path case-insensitively (or None if missing)."""
        parts = [p for p in (rel_path or "").replace("\\", "/").split("/") if p]
        if not parts:
            return None
        parent = "/".join(parts[:-1])
        target_low = parts[-1].lower()
        for name, is_dir, start_cluster, file_size in self.list_dir(parent):
            if not is_dir and name.lower() == target_low:
                if file_size == 0:
                    return b""
                want = file_size if max_bytes is None else min(file_size, max_bytes)
                return self._read_chain(start_cluster, max_size=want)
        return None


def _is_within_dir(target: Path, root: Path, allow_equal: bool = False) -> bool:
    t_norm = os.path.normcase(str(target.resolve()))
    r_norm = os.path.normcase(str(root.resolve()))
    try:
        if os.path.commonpath([r_norm, t_norm]) != r_norm:
            return False
    except ValueError:
        return False
    return True if allow_equal else (t_norm != r_norm)


def _is_safe_rel_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        return False
    parts = [p for p in norm.split("/") if p]
    return bool(parts) and all(p not in (".", "..") for p in parts)


def list_fat_image_files(image_bytes: bytes) -> List[str]:
    """List all file paths inside a FAT12/16/32 filesystem image."""
    reader = _FatReader(image_bytes)
    return [rel for rel, is_dir, _cl, _sz in reader.iter_entries() if not is_dir]


def extract_fat_image(image_bytes: bytes, dest_dir: Path, prefix: str = "") -> List[Path]:
    """Extract files from a FAT12/16/32 image into dest_dir safely."""
    reader = _FatReader(image_bytes)
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    pref_norm = prefix.replace("\\", "/").strip("/").lower()
    extracted: List[Path] = []
    for rel, is_dir, start_cluster, file_size in reader.iter_entries():
        if is_dir:
            continue
        if not _is_safe_rel_path(rel):
            raise ValueError(f"Unsafe path traversal in FAT image: {rel!r}")
        if pref_norm and not (rel.lower() == pref_norm or rel.lower().startswith(pref_norm + "/")):
            continue
        target = (dest_root / rel).resolve()
        if not _is_within_dir(target, dest_root, allow_equal=False):
            raise ValueError(f"Unsafe extraction target outside dest_dir: {rel!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(reader.read_file(start_cluster, file_size))
        extracted.append(target)
    return extracted


def _pick_fat32_spc(total_sectors: int) -> int:
    mb = (total_sectors * SECTOR_SIZE) // (1024 * 1024)
    if mb <= 260:
        return 1
    if mb <= 8192:
        return 8
    if mb <= 16384:
        return 16
    if mb <= 32768:
        return 32
    return 64


def format_fat32_stream(stream, size_bytes: int, volume_label: str = "LINEBOOT") -> str:
    """Format a seekable binary stream as FAT32 and return volume UUID like 'ABCD-1234'."""
    total_sectors = size_bytes // SECTOR_SIZE
    if total_sectors < 2048:
        raise ValueError(f"Volume too small to format FAT32: {size_bytes} bytes")
    bps = SECTOR_SIZE
    reserved = 32
    num_fats = 2
    spc = _pick_fat32_spc(total_sectors)
    # FAT32 sectors per FAT calculation (Microsoft formula)
    tmp1 = total_sectors - reserved
    tmp2 = (256 * spc + num_fats) // 2
    spf = (tmp1 + tmp2 - 1) // tmp2
    if spf < 1:
        spf = 1

    serial = random.SystemRandom().randint(0x10000000, 0xFFFFFFFE)
    uuid_str = f"{(serial >> 16) & 0xFFFF:04X}-{serial & 0xFFFF:04X}"
    label_11 = _sanitize_label_11(volume_label)

    # Boot sector
    vbr = bytearray(512)
    vbr[0:3] = b"\xEB\x58\x90"
    vbr[3:11] = b"MSDOS5.0"
    struct.pack_into(
        "<HBHBHHBHHHII",
        vbr,
        11,
        bps,
        spc,
        reserved,
        num_fats,
        0,  # root entries 0 for FAT32
        0,  # tot16
        0xF8,
        0,  # spf16
        63,
        255,
        0,
        total_sectors,
    )
    struct.pack_into("<IHHIHH", vbr, 36, spf, 0, 0, 2, 1, 6)
    vbr[64] = 0x80
    vbr[66] = 0x29
    struct.pack_into("<I", vbr, 67, serial)
    vbr[71:82] = label_11
    vbr[82:90] = b"FAT32   "
    vbr[510:512] = b"\x55\xAA"

    # FSInfo sector
    fsinfo = bytearray(512)
    struct.pack_into("<I", fsinfo, 0, 0x41615252)
    struct.pack_into("<I", fsinfo, 484, 0x61417272)
    data_sectors = total_sectors - reserved - num_fats * spf
    free_clusters = max(0, (data_sectors // spc) - 1)
    struct.pack_into("<II", fsinfo, 488, free_clusters, 3)
    struct.pack_into("<I", fsinfo, 508, 0xAA550000)

    # Write reserved area (zeroed except VBR/FSInfo and backup at sector 6/7)
    stream.seek(0)
    stream.write(bytes(vbr))
    stream.write(bytes(fsinfo))
    zero_sec = b"\x00" * 512
    for _ in range(4):
        stream.write(zero_sec)
    stream.write(bytes(vbr))
    stream.write(bytes(fsinfo))
    stream.write(zero_sec * (reserved - 8))

    # Zero both FAT tables and write initial 3 entries (media, EOC, root EOC)
    fat_init = struct.pack("<III", 0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF)
    zero_chunk = b"\x00" * (64 * 1024)
    for fidx in range(num_fats):
        foff = (reserved + fidx * spf) * bps
        stream.seek(foff)
        remaining = spf * bps
        while remaining > 0:
            step = min(remaining, len(zero_chunk))
            stream.write(zero_chunk[:step])
            remaining -= step
        stream.seek(foff)
        stream.write(fat_init)

    # Root directory cluster (cluster 2) with volume label entry
    root_off = (reserved + num_fats * spf) * bps
    stream.seek(root_off)
    root_cluster_bytes = bytearray(spc * bps)
    root_cluster_bytes[0:32] = _pack_dir_entry(label_11, 0x08, 0, 0)
    stream.write(bytes(root_cluster_bytes))
    stream.flush()
    return uuid_str
