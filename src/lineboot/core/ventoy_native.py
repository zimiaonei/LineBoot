from __future__ import annotations

import lzma
import os
import struct
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from lineboot.core.iso_inspector import GPT_TYPE_BASIC_DATA, GPT_TYPE_ESP
from lineboot.core.ventoy_provider import VentoyBundle

SECTOR_SIZE = 512
ALIGN_1MIB_SECTORS = 2048
VTOYEFI_SECTORS = 65536  # 32 MiB
GPT_ENTRY_COUNT = 128
GPT_ENTRY_SIZE = 128
GPT_ARRAY_SECTORS = (GPT_ENTRY_COUNT * GPT_ENTRY_SIZE) // SECTOR_SIZE  # 32 sectors
GPT_RESERVED_SECTORS = 1 + GPT_ARRAY_SECTORS  # 33 sectors


@dataclass
class GptPartitionSpec:
    name: str
    type_guid: str
    start_lba: int
    end_lba: int  # inclusive
    attributes: int = 0
    unique_guid: Optional[str] = None

    @property
    def sector_count(self) -> int:
        return self.end_lba - self.start_lba + 1

    @property
    def size_bytes(self) -> int:
        return self.sector_count * SECTOR_SIZE


def guid_str_to_mixed_endian_bytes(guid_str: str) -> bytes:
    u = uuid.UUID(guid_str)
    return u.bytes_le


def mixed_endian_bytes_to_guid_str(raw: bytes) -> str:
    return str(uuid.UUID(bytes_le=raw)).upper()


def build_protective_mbr(total_sectors: int, boot_code_440: Optional[bytes] = None) -> bytes:
    mbr = bytearray(SECTOR_SIZE)
    if boot_code_440:
        mbr[0 : min(440, len(boot_code_440))] = boot_code_440[:440]
    # Single GPT protective partition entry at offset 446
    lba_len = min(total_sectors - 1, 0xFFFFFFFF)
    mbr[446] = 0x00  # non-bootable
    mbr[447:450] = b"\x00\x02\x00"  # CHS start
    mbr[450] = 0xEE  # GPT protective
    mbr[451:454] = b"\xFF\xFF\xFF"  # CHS end
    struct.pack_into("<II", mbr, 454, 1, lba_len)
    mbr[510:512] = b"\x55\xAA"
    return bytes(mbr)


def _build_gpt_header(
    my_lba: int,
    alt_lba: int,
    first_usable_lba: int,
    last_usable_lba: int,
    disk_guid_bytes: bytes,
    entry_lba: int,
    entry_array_crc: int,
) -> bytes:
    hdr = bytearray(SECTOR_SIZE)
    struct.pack_into(
        "<8sIIIIQQQQ16sQIII",
        hdr,
        0,
        b"EFI PART",
        0x00010000,  # revision 1.0
        92,  # header size
        0,  # header CRC placeholder
        0,  # reserved
        my_lba,
        alt_lba,
        first_usable_lba,
        last_usable_lba,
        disk_guid_bytes,
        entry_lba,
        GPT_ENTRY_COUNT,
        GPT_ENTRY_SIZE,
        entry_array_crc,
    )
    crc = zlib.crc32(bytes(hdr[:92])) & 0xFFFFFFFF
    struct.pack_into("<I", hdr, 16, crc)
    return bytes(hdr)


def build_gpt_tables(
    total_sectors: int,
    partitions: List[GptPartitionSpec],
    disk_guid: Optional[str] = None,
) -> Tuple[bytes, bytes]:
    """Return (primary_lba1_to_33_bytes, backup_last33_bytes)."""
    if total_sectors < 2048 + 64:
        raise ValueError(f"Disk too small for GPT: {total_sectors} sectors")
    if len(partitions) > GPT_ENTRY_COUNT:
        raise ValueError(f"Too many GPT partitions: {len(partitions)}")

    d_guid = guid_str_to_mixed_endian_bytes(disk_guid or str(uuid.uuid4()))
    entry_array = bytearray(GPT_ENTRY_COUNT * GPT_ENTRY_SIZE)
    for idx, part in enumerate(partitions):
        off = idx * GPT_ENTRY_SIZE
        t_bytes = guid_str_to_mixed_endian_bytes(part.type_guid)
        u_bytes = guid_str_to_mixed_endian_bytes(part.unique_guid or str(uuid.uuid4()))
        name_utf16 = part.name[:36].encode("utf-16le").ljust(72, b"\x00")
        entry_array[off : off + 16] = t_bytes
        entry_array[off + 16 : off + 32] = u_bytes
        struct.pack_into("<QQQ", entry_array, off + 32, part.start_lba, part.end_lba, part.attributes)
        entry_array[off + 56 : off + 128] = name_utf16

    entry_crc = zlib.crc32(bytes(entry_array)) & 0xFFFFFFFF
    first_usable = 1 + GPT_RESERVED_SECTORS  # LBA 34
    last_usable = total_sectors - 1 - GPT_RESERVED_SECTORS

    primary_hdr = _build_gpt_header(
        my_lba=1,
        alt_lba=total_sectors - 1,
        first_usable_lba=first_usable,
        last_usable_lba=last_usable,
        disk_guid_bytes=d_guid,
        entry_lba=2,
        entry_array_crc=entry_crc,
    )
    backup_hdr = _build_gpt_header(
        my_lba=total_sectors - 1,
        alt_lba=1,
        first_usable_lba=first_usable,
        last_usable_lba=last_usable,
        disk_guid_bytes=d_guid,
        entry_lba=total_sectors - GPT_RESERVED_SECTORS,
        entry_array_crc=entry_crc,
    )

    primary_blob = primary_hdr + bytes(entry_array)
    backup_blob = bytes(entry_array) + backup_hdr
    return primary_blob, backup_blob


def _verify_and_parse_header(hdr_bytes: bytes) -> Tuple[int, int, int, int, int]:
    if len(hdr_bytes) < 92 or hdr_bytes[:8] != b"EFI PART":
        raise ValueError("Invalid GPT header signature")
    hdr_size = struct.unpack_from("<I", hdr_bytes, 12)[0]
    stored_crc = struct.unpack_from("<I", hdr_bytes, 16)[0]
    check_buf = bytearray(hdr_bytes[:hdr_size])
    struct.pack_into("<I", check_buf, 16, 0)
    calc_crc = zlib.crc32(bytes(check_buf)) & 0xFFFFFFFF
    if stored_crc != calc_crc:
        raise ValueError("GPT header CRC32 mismatch")
    entry_lba, num_entries, entry_size, entry_crc = struct.unpack_from("<QIII", hdr_bytes, 72)
    return entry_lba, num_entries, entry_size, entry_crc, hdr_size


def parse_gpt_table(device_stream, total_sectors: int) -> List[GptPartitionSpec]:
    """Parse and CRC-verify both Primary and Backup GPT tables from a seekable binary stream."""
    device_stream.seek(SECTOR_SIZE)
    prim_hdr = device_stream.read(SECTOR_SIZE)
    p_entry_lba, p_num, p_sz, p_crc, _ = _verify_and_parse_header(prim_hdr)

    device_stream.seek(p_entry_lba * SECTOR_SIZE)
    prim_entries = device_stream.read(p_num * p_sz)
    if (zlib.crc32(prim_entries) & 0xFFFFFFFF) != p_crc:
        raise ValueError("Primary GPT partition entry array CRC32 mismatch")

    # Verify backup GPT header & entry array
    device_stream.seek((total_sectors - 1) * SECTOR_SIZE)
    bak_hdr = device_stream.read(SECTOR_SIZE)
    b_entry_lba, b_num, b_sz, b_crc, _ = _verify_and_parse_header(bak_hdr)
    device_stream.seek(b_entry_lba * SECTOR_SIZE)
    bak_entries = device_stream.read(b_num * b_sz)
    if (zlib.crc32(bak_entries) & 0xFFFFFFFF) != b_crc:
        raise ValueError("Backup GPT partition entry array CRC32 mismatch")

    parts: List[GptPartitionSpec] = []
    zero_guid = b"\x00" * 16
    for idx in range(p_num):
        off = idx * p_sz
        raw = prim_entries[off : off + p_sz]
        if len(raw) < 128 or raw[0:16] == zero_guid:
            continue
        t_guid = mixed_endian_bytes_to_guid_str(raw[0:16])
        u_guid = mixed_endian_bytes_to_guid_str(raw[16:32])
        start_lba, end_lba, attrs = struct.unpack_from("<QQQ", raw, 32)
        name_raw = raw[56:128].decode("utf-16le", errors="ignore").split("\x00", 1)[0]
        parts.append(
            GptPartitionSpec(
                name=name_raw,
                type_guid=t_guid,
                start_lba=start_lba,
                end_lba=end_lba,
                attributes=attrs,
                unique_guid=u_guid,
            )
        )
    return parts


@dataclass
class GptDiskLayout:
    disk_guid: str
    first_usable_lba: int
    last_usable_lba: int
    slots: Dict[int, GptPartitionSpec]


def build_gpt_tables_from_slots(
    total_sectors: int,
    slots: Dict[int, GptPartitionSpec],
    disk_guid: Optional[str] = None,
) -> Tuple[bytes, bytes]:
    """Build (primary_lba1_to_33_bytes, backup_last33_bytes) preserving exact 1-based GPT slots."""
    if total_sectors < 2048 + 64:
        raise ValueError(f"Disk too small for GPT: {total_sectors} sectors")

    d_guid = guid_str_to_mixed_endian_bytes(disk_guid or str(uuid.uuid4()))
    entry_array = bytearray(GPT_ENTRY_COUNT * GPT_ENTRY_SIZE)
    for slot_idx, part in slots.items():
        if slot_idx < 1 or slot_idx > GPT_ENTRY_COUNT:
            raise ValueError(f"Invalid GPT slot index: {slot_idx} (must be 1..{GPT_ENTRY_COUNT})")
        off = (slot_idx - 1) * GPT_ENTRY_SIZE
        t_bytes = guid_str_to_mixed_endian_bytes(part.type_guid)
        u_bytes = guid_str_to_mixed_endian_bytes(part.unique_guid or str(uuid.uuid4()))
        name_utf16 = part.name[:36].encode("utf-16le").ljust(72, b"\x00")
        entry_array[off : off + 16] = t_bytes
        entry_array[off + 16 : off + 32] = u_bytes
        struct.pack_into("<QQQ", entry_array, off + 32, part.start_lba, part.end_lba, part.attributes)
        entry_array[off + 56 : off + 128] = name_utf16

    entry_crc = zlib.crc32(bytes(entry_array)) & 0xFFFFFFFF
    first_usable = 1 + GPT_RESERVED_SECTORS  # LBA 34
    last_usable = total_sectors - 1 - GPT_RESERVED_SECTORS

    primary_hdr = _build_gpt_header(
        my_lba=1,
        alt_lba=total_sectors - 1,
        first_usable_lba=first_usable,
        last_usable_lba=last_usable,
        disk_guid_bytes=d_guid,
        entry_lba=2,
        entry_array_crc=entry_crc,
    )
    backup_hdr = _build_gpt_header(
        my_lba=total_sectors - 1,
        alt_lba=1,
        first_usable_lba=first_usable,
        last_usable_lba=last_usable,
        disk_guid_bytes=d_guid,
        entry_lba=total_sectors - GPT_RESERVED_SECTORS,
        entry_array_crc=entry_crc,
    )

    primary_blob = primary_hdr + bytes(entry_array)
    backup_blob = bytes(entry_array) + backup_hdr
    return primary_blob, backup_blob


def read_gpt_layout(device_stream, total_sectors: int) -> GptDiskLayout:
    """Read and CRC-verify both Primary and Backup GPT tables, preserving exact 1-based slot indices."""
    device_stream.seek(SECTOR_SIZE)
    prim_hdr = device_stream.read(SECTOR_SIZE)
    p_entry_lba, p_num, p_sz, p_crc, _ = _verify_and_parse_header(prim_hdr)
    first_usable_lba, last_usable_lba = struct.unpack_from("<QQ", prim_hdr, 40)
    disk_guid = mixed_endian_bytes_to_guid_str(prim_hdr[56:72])

    device_stream.seek(p_entry_lba * SECTOR_SIZE)
    prim_entries = device_stream.read(p_num * p_sz)
    if (zlib.crc32(prim_entries) & 0xFFFFFFFF) != p_crc:
        raise ValueError("Primary GPT partition entry array CRC32 mismatch")

    device_stream.seek((total_sectors - 1) * SECTOR_SIZE)
    bak_hdr = device_stream.read(SECTOR_SIZE)
    b_entry_lba, b_num, b_sz, b_crc, _ = _verify_and_parse_header(bak_hdr)
    device_stream.seek(b_entry_lba * SECTOR_SIZE)
    bak_entries = device_stream.read(b_num * b_sz)
    if (zlib.crc32(bak_entries) & 0xFFFFFFFF) != b_crc:
        raise ValueError("Backup GPT partition entry array CRC32 mismatch")

    slots: Dict[int, GptPartitionSpec] = {}
    zero_guid = b"\x00" * 16
    for idx in range(p_num):
        off = idx * p_sz
        raw = prim_entries[off : off + p_sz]
        if len(raw) < 128 or raw[0:16] == zero_guid:
            continue
        t_guid = mixed_endian_bytes_to_guid_str(raw[0:16])
        u_guid = mixed_endian_bytes_to_guid_str(raw[16:32])
        start_lba, end_lba, attrs = struct.unpack_from("<QQQ", raw, 32)
        name_raw = raw[56:128].decode("utf-16le", errors="ignore").split("\x00", 1)[0]
        slots[idx + 1] = GptPartitionSpec(
            name=name_raw,
            type_guid=t_guid,
            start_lba=start_lba,
            end_lba=end_lba,
            attributes=attrs,
            unique_guid=u_guid,
        )
    return GptDiskLayout(
        disk_guid=disk_guid,
        first_usable_lba=first_usable_lba,
        last_usable_lba=last_usable_lba,
        slots=slots,
    )


def write_gpt_layout(device_stream, total_sectors: int, layout: GptDiskLayout) -> None:
    """Write slot-preserving Primary and Backup GPT tables and flush."""
    primary_blob, backup_blob = build_gpt_tables_from_slots(
        total_sectors, layout.slots, disk_guid=layout.disk_guid
    )
    device_stream.seek(SECTOR_SIZE)
    device_stream.write(primary_blob)
    device_stream.seek((total_sectors - GPT_RESERVED_SECTORS) * SECTOR_SIZE)
    device_stream.write(backup_blob)
    device_stream.flush()
    if hasattr(device_stream, "fileno"):
        try:
            os.fsync(device_stream.fileno())
        except OSError:
            pass


def install_ventoy_gpt_native(
    device_path: Path,
    total_bytes: int,
    reserve_mb: int,
    bundle: VentoyBundle,
    format_part1_cb: Optional[Callable[[GptPartitionSpec], None]] = None,
) -> Tuple[GptPartitionSpec, GptPartitionSpec]:
    """Write a complete Ventoy-compatible GPT layout natively (used on LoongArch64 Linux & Mock)."""
    if bundle.boot_img is None or bundle.core_img_xz is None or bundle.disk_img_xz is None:
        raise ValueError("Ventoy 核心包缺少 boot/boot.img、core.img.xz 或 ventoy.disk.img.xz")

    total_sectors = total_bytes // SECTOR_SIZE
    reserve_sectors = (max(0, int(reserve_mb)) * 1024 * 1024) // SECTOR_SIZE

    # Align usable tail end down to 2048-sector (1 MiB) boundary leaving room for backup GPT (33 sectors)
    usable_end = total_sectors - GPT_RESERVED_SECTORS - 1
    part2_end_unaligned = usable_end - reserve_sectors
    # Keep 2048-sector alignment for partition starts/ends
    part2_end = (part2_end_unaligned // ALIGN_1MIB_SECTORS) * ALIGN_1MIB_SECTORS - 1
    if reserve_sectors == 0 and (part2_end_unaligned + 1) % ALIGN_1MIB_SECTORS == 0:
        part2_end = part2_end_unaligned
    part2_start = part2_end - VTOYEFI_SECTORS + 1
    part1_start = ALIGN_1MIB_SECTORS
    part1_end = part2_start - 1

    if part1_end <= part1_start + 2048:
        raise ValueError("目标磁盘容量不足以容纳 Ventoy 分区及指定保留空间")

    p1 = GptPartitionSpec(
        name="Ventoy",
        type_guid=GPT_TYPE_BASIC_DATA,
        start_lba=part1_start,
        end_lba=part1_end,
        attributes=0,
    )
    p2 = GptPartitionSpec(
        name="VTOYEFI",
        type_guid=GPT_TYPE_ESP,
        start_lba=part2_start,
        end_lba=part2_end,
        attributes=0,
    )

    boot_code = bytearray(bundle.boot_img.read_bytes()[:440])
    core_raw = lzma.decompress(bundle.core_img_xz.read_bytes())
    disk_img = lzma.decompress(bundle.disk_img_xz.read_bytes())

    max_core_bytes = (ALIGN_1MIB_SECTORS - 34) * SECTOR_SIZE  # 2014 * 512
    if len(core_raw) > max_core_bytes:
        # Official Ventoy core.img.xz is padded to 2047 sectors for MBR (LBA 1..2047);
        # VentoyWorker.sh writes only the first 2014 sectors at LBA 34 for GPT.
        trailing = core_raw[max_core_bytes:]
        if any(trailing):
            raise ValueError(
                f"core.img 有效载荷超过 GPT 间隙上限 ({len(core_raw)} > {max_core_bytes})"
            )
        core_raw = core_raw[:max_core_bytes]

    core_buf = bytearray(core_raw)
    # Match official VentoyWorker.sh GPT bootstrap offset patches:
    # byte 92 in boot.img: 0x01 -> 0x22 (LBA 34), byte 500 in core.img (offset 17908): 0x02 -> 0x23 (LBA 35)
    if len(boot_code) > 92 and boot_code[92] == 0x01 and len(core_buf) > 500 and core_buf[500] == 0x02:
        boot_code[92] = 0x22
        core_buf[500] = 0x23
    core_img = bytes(core_buf)

    max_vtoyefi_bytes = VTOYEFI_SECTORS * SECTOR_SIZE
    if len(disk_img) > max_vtoyefi_bytes:
        raise ValueError(f"ventoy.disk.img 大小超过 32 MiB ({len(disk_img)} > {max_vtoyefi_bytes})")

    mbr = build_protective_mbr(total_sectors, boot_code_440=bytes(boot_code))
    primary_gpt, backup_gpt = build_gpt_tables(total_sectors, [p1, p2])

    with Path(device_path).open("r+b") as fp:
        # LBA 0 protective MBR + Ventoy boot code
        fp.seek(0)
        fp.write(mbr)
        # LBA 1..33 primary GPT
        fp.seek(SECTOR_SIZE)
        fp.write(primary_gpt)
        # LBA 34..2047 core.img
        fp.seek(34 * SECTOR_SIZE)
        fp.write(core_img)
        # Partition 2 VTOYEFI raw image
        fp.seek(p2.start_lba * SECTOR_SIZE)
        fp.write(disk_img)
        if len(disk_img) < max_vtoyefi_bytes:
            fp.write(b"\x00" * (max_vtoyefi_bytes - len(disk_img)))
        # Backup GPT at tail 33 sectors
        fp.seek((total_sectors - GPT_RESERVED_SECTORS) * SECTOR_SIZE)
        fp.write(backup_gpt)
        fp.flush()

    if format_part1_cb is not None:
        format_part1_cb(p1)

    return p1, p2
