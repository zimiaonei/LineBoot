from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from lineboot.core.fat_reader import StreamFatReader, format_fat32_stream
from lineboot.core.iso_inspector import GPT_TYPE_ESP
from lineboot.core.models import DiskInfo, LocalVolumeInfo, PartitionInfo
from lineboot.core.platform.base import (
    DiskBackend,
    DiskOperationError,
    assert_safe_target_disk,
)
from lineboot.core.ventoy_native import (
    ALIGN_1MIB_SECTORS,
    GPT_ENTRY_COUNT,
    SECTOR_SIZE,
    VTOYEFI_SECTORS,
    GptPartitionSpec,
    install_ventoy_gpt_native,
    read_gpt_layout,
    write_gpt_layout,
)
from lineboot.core.ventoy_provider import VentoyBundle

_CHUNK_SIZE = 8 * 1024 * 1024


def _assert_safe_regular_image_path(path: Path) -> Path:
    raw_str = str(path)
    if raw_str.startswith("/dev/") or raw_str.startswith("\\\\.\\"):
        raise DiskOperationError(f"Refusing to operate on device path: {raw_str}")
    resolved = path.resolve()
    res_str = str(resolved)
    if res_str.startswith("/dev/") or res_str.startswith("\\\\.\\"):
        raise DiskOperationError(f"Refusing to operate on resolved device path: {res_str}")
    if resolved.exists():
        st = os.stat(str(resolved))
        if stat.S_ISBLK(st.st_mode) or stat.S_ISCHR(st.st_mode):
            raise DiskOperationError(f"Refusing to operate on special device file: {res_str}")
    return resolved


def _run_cmd(cmd: List[str], timeout: int = 180) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DiskOperationError(f"Command failed ({' '.join(cmd)}): {detail}")
    return proc.stdout


def _safe_fat_label(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "", (raw or "LINEBOOT").upper())
    return (cleaned[:11] or "LINEBOOT")


def _is_vtoyefi_part(part: PartitionInfo) -> bool:
    return (
        part.label.upper() == "VTOYEFI"
        or part.name.upper() == "VTOYEFI"
        or (
            part.size_bytes == VTOYEFI_SECTORS * SECTOR_SIZE
            and part.type_guid.upper() == GPT_TYPE_ESP.upper()
        )
    )


class _FileSliceStream:
    """Bounded seekable stream exposing one partition byte slice inside a raw .img file."""

    def __init__(self, fp, base_offset: int, max_size: int, writable: bool) -> None:
        self._fp = fp
        self._base = int(base_offset)
        self._size = int(max_size)
        self._writable = writable
        self._pos = 0

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            new_pos = offset
        elif whence == 1:
            new_pos = self._pos + offset
        elif whence == 2:
            new_pos = self._size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        if new_pos < 0:
            raise OSError("Seek before start of partition slice")
        self._pos = new_pos
        return self._pos

    def read(self, n: int = -1) -> bytes:
        rem = max(0, self._size - self._pos)
        want = rem if n is None or n < 0 else min(n, rem)
        if want <= 0:
            return b""
        self._fp.seek(self._base + self._pos)
        data = self._fp.read(want)
        self._pos += len(data)
        return data

    def write(self, data) -> int:
        if not self._writable:
            raise OSError("Slice stream is read-only")
        mv = memoryview(data)
        length = len(mv)
        if self._pos + length > self._size:
            raise OSError(
                f"Write exceeds partition boundary ({self._pos + length} > {self._size})"
            )
        self._fp.seek(self._base + self._pos)
        written = self._fp.write(mv)
        if written is None:
            written = length
        self._pos += written
        return written

    def flush(self) -> None:
        self._fp.flush()


@dataclass
class _ImageDiskEntry:
    disk_id: str
    img_path: Path
    size_bytes: int
    model: str
    serial: str


@dataclass
class _ActiveMount:
    loop_dev: str
    mount_dir: Path


class RawImageDiskBackend(DiskBackend):
    """DiskBackend operating strictly on sparse raw .img files via GPT + offset loop devices."""

    def __init__(self, fat32_formatter: str = "mkfs") -> None:
        if fat32_formatter not in ("mkfs", "python"):
            raise ValueError(f"Unsupported fat32_formatter: {fat32_formatter!r}")
        self.fat32_formatter = fat32_formatter
        self._lock = threading.RLock()
        self._disks: Dict[str, _ImageDiskEntry] = {}
        self._mounts: Dict[Tuple[str, int], _ActiveMount] = {}

    def __enter__(self) -> "RawImageDiskBackend":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            keys = list(self._mounts.keys())
        for disk_id, part_index in keys:
            try:
                self.unmount_partition(disk_id, part_index)
            except Exception:
                pass

    def add_image_disk(
        self,
        disk_id: str,
        img_path: Path,
        size_bytes: Optional[int] = None,
        model: str = "QEMU Virtual USB",
        serial: Optional[str] = None,
        recreate: bool = False,
    ) -> DiskInfo:
        safe_path = _assert_safe_regular_image_path(Path(img_path))
        safe_path.parent.mkdir(parents=True, exist_ok=True)
        if recreate and safe_path.exists():
            safe_path.unlink()
        if not safe_path.exists():
            if size_bytes is None or size_bytes < 64 * 1024 * 1024:
                raise DiskOperationError("size_bytes >= 64 MiB is required when creating a new image")
            aligned_size = (int(size_bytes) // SECTOR_SIZE) * SECTOR_SIZE
            with safe_path.open("wb") as fp:
                fp.truncate(aligned_size)
        elif size_bytes is not None and recreate:
            aligned_size = (int(size_bytes) // SECTOR_SIZE) * SECTOR_SIZE
            with safe_path.open("wb") as fp:
                fp.truncate(aligned_size)

        actual_size = (safe_path.stat().st_size // SECTOR_SIZE) * SECTOR_SIZE
        entry = _ImageDiskEntry(
            disk_id=disk_id,
            img_path=safe_path,
            size_bytes=actual_size,
            model=model,
            serial=serial or f"QEMU-{disk_id.upper()}",
        )
        with self._lock:
            self._disks[disk_id] = entry
        return self.get_disk_info(disk_id)

    def _get_entry(self, disk_id: str) -> _ImageDiskEntry:
        with self._lock:
            entry = self._disks.get(disk_id)
        if entry is None:
            raise DiskOperationError(f"Unknown raw image disk_id: {disk_id}")
        _assert_safe_regular_image_path(entry.img_path)
        return entry

    def _probe_partition_fs(self, fp, spec: GptPartitionSpec) -> Tuple[str, str, Optional[str]]:
        base = spec.start_lba * SECTOR_SIZE
        size = spec.size_bytes
        if size < SECTOR_SIZE:
            return "", "", None
        fp.seek(base)
        vbr = fp.read(min(SECTOR_SIZE, size))
        if len(vbr) >= 11 and vbr[3:11] == b"NTFS    ":
            return "NTFS", spec.name or "Ventoy", None
        if len(vbr) >= 512 and vbr[510:512] == b"\x55\xAA":
            try:
                slice_fp = _FileSliceStream(fp, base, size, writable=False)
                reader = StreamFatReader(slice_fp)
                return f"FAT{reader.fat_type}", reader.volume_label or spec.name, reader.volume_uuid
            except Exception:
                pass
        if size > 0x8006:
            fp.seek(base + 0x8001)
            magic = fp.read(5)
            if magic == b"CD001":
                fp.seek(base + 0x8028)
                vol_id = fp.read(32).decode("utf-8", errors="ignore").strip()
                return "ISO9660", vol_id or spec.name, None
        return "", "", None

    def _read_disk_info(self, entry: _ImageDiskEntry) -> DiskInfo:
        total_sectors = entry.size_bytes // SECTOR_SIZE
        parts: List[PartitionInfo] = []
        if entry.img_path.exists() and total_sectors > 2048:
            with entry.img_path.open("rb") as fp:
                try:
                    layout = read_gpt_layout(fp, total_sectors)
                    for slot_idx in sorted(layout.slots.keys()):
                        spec = layout.slots[slot_idx]
                        fs_type, label, vol_uuid = self._probe_partition_fs(fp, spec)
                        with self._lock:
                            active = self._mounts.get((entry.disk_id, slot_idx))
                            mp_str = str(active.mount_dir) if active is not None else None
                        parts.append(
                            PartitionInfo(
                                index=slot_idx,
                                start_lba=spec.start_lba,
                                sector_count=spec.sector_count,
                                size_bytes=spec.size_bytes,
                                type_guid=spec.type_guid.upper(),
                                name=spec.name,
                                fs_type=fs_type,
                                label=label,
                                mountpoint=mp_str,
                                uuid=vol_uuid,
                            )
                        )
                except Exception:
                    parts = []
        return DiskInfo(
            disk_id=entry.disk_id,
            device_path=str(entry.img_path),
            model=entry.model,
            serial=entry.serial,
            size_bytes=entry.size_bytes,
            bus_type="USB",
            is_removable_usb=True,
            is_system=False,
            is_boot=False,
            partitions=parts,
        )

    @contextmanager
    def _offset_loop(self, img_path: Path, offset_bytes: int, size_bytes: int):
        _assert_safe_regular_image_path(img_path)
        if not shutil.which("losetup"):
            raise DiskOperationError("losetup not found in PATH")
        loop_dev = _run_cmd(
            [
                "losetup",
                "-f",
                "--show",
                "-o",
                str(int(offset_bytes)),
                "--sizelimit",
                str(int(size_bytes)),
                str(img_path),
            ]
        ).strip()
        if not loop_dev.startswith("/dev/loop"):
            raise DiskOperationError(f"Unexpected losetup output: {loop_dev!r}")
        try:
            yield loop_dev
        finally:
            subprocess.run(["losetup", "-d", loop_dev], capture_output=True)

    def _get_partition_spec(self, disk_id: str, part_index: int) -> Tuple[_ImageDiskEntry, GptPartitionSpec]:
        entry = self._get_entry(disk_id)
        total_sectors = entry.size_bytes // SECTOR_SIZE
        with entry.img_path.open("rb") as fp:
            layout = read_gpt_layout(fp, total_sectors)
        spec = layout.slots.get(part_index)
        if spec is None:
            raise DiskOperationError(f"Partition {part_index} not found on {disk_id}")
        return entry, spec

    def is_elevated(self) -> bool:
        return True

    def list_usb_disks(self) -> List[DiskInfo]:
        with self._lock:
            entries = list(self._disks.values())
        return [self._read_disk_info(e) for e in entries]

    def get_disk_info(self, disk_id: str) -> DiskInfo:
        return self._read_disk_info(self._get_entry(disk_id))

    def list_local_backup_volumes(self) -> List[LocalVolumeInfo]:
        return []

    def read_partition_header(
        self, disk_id: str, partition: PartitionInfo, num_bytes: int = 4096
    ) -> bytes:
        entry = self._get_entry(disk_id)
        with entry.img_path.open("rb") as fp:
            fp.seek(partition.start_lba * SECTOR_SIZE)
            return fp.read(min(num_bytes, partition.size_bytes))

    def install_ventoy_gpt(
        self,
        disk_id: str,
        reserve_mb: int,
        bundle: VentoyBundle,
        progress_cb: Optional[Callable[[float, str], None]] = None,
    ) -> None:
        entry = self._get_entry(disk_id)
        disk = self._read_disk_info(entry)
        assert_safe_target_disk(disk)
        if progress_cb is not None:
            progress_cb(0.1, "Installing Ventoy GPT natively onto raw image")

        def _format_part1(p1: GptPartitionSpec) -> None:
            with self._offset_loop(entry.img_path, p1.start_lba * SECTOR_SIZE, p1.size_bytes) as lp:
                if shutil.which("mkfs.ntfs"):
                    _run_cmd(["mkfs.ntfs", "-F", "-Q", "-c", "4096", "-L", "Ventoy", lp])
                elif shutil.which("mkfs.exfat"):
                    _run_cmd(["mkfs.exfat", "-L", "Ventoy", lp])
                else:
                    _run_cmd(["mkfs.vfat", "-F", "32", "-n", "VENTOY", lp])

        install_ventoy_gpt_native(
            entry.img_path,
            entry.size_bytes,
            reserve_mb=int(max(0, reserve_mb)),
            bundle=bundle,
            format_part1_cb=_format_part1,
        )
        if progress_cb is not None:
            progress_cb(1.0, "Ventoy GPT installed")

    def toggle_vtoyefi_arm64(self, disk_id: str, disable: bool) -> bool:
        mp = self.mount_partition(disk_id, 2)
        try:
            efi_dir = mp / "EFI" / "BOOT"
            if not efi_dir.exists():
                for child in mp.iterdir():
                    if child.name.lower() == "efi" and child.is_dir():
                        for sub in child.iterdir():
                            if sub.name.lower() == "boot" and sub.is_dir():
                                efi_dir = sub
                                break
            active = None
            disabled = None
            if efi_dir.exists():
                for item in efi_dir.iterdir():
                    low = item.name.lower()
                    if low == "bootaa64.efi":
                        active = item
                    elif low == "bootaa64.efi.disabled":
                        disabled = item
            if disable:
                if active is not None and active.exists():
                    target = efi_dir / "BOOTAA64.EFI.disabled"
                    if disabled is not None and disabled.exists() and disabled != target:
                        disabled.unlink()
                    elif target.exists():
                        target.unlink()
                    active.rename(target)
                return True
            if disabled is not None and disabled.exists():
                target = efi_dir / "BOOTAA64.EFI"
                if active is not None and active.exists() and active != target:
                    active.unlink()
                elif target.exists():
                    target.unlink()
                disabled.rename(target)
            return True
        finally:
            self.unmount_partition(disk_id, 2, mp)

    def get_vtoyefi_arm64_disabled(self, disk_id: str) -> bool:
        with self.open_partition_raw_reader(disk_id, 2) as raw_fp:
            reader = StreamFatReader(raw_fp)
            names = {
                name.upper()
                for name, is_dir, _c, _s in reader.list_dir("EFI/BOOT")
                if not is_dir
            }
            return ("BOOTAA64.EFI.DISABLED" in names) and ("BOOTAA64.EFI" not in names)

    def create_gpt_partition(
        self,
        disk_id: str,
        size_bytes: int,
        type_guid: str,
        name: str,
        start_lba: Optional[int] = None,
    ) -> PartitionInfo:
        entry = self._get_entry(disk_id)
        disk = self._read_disk_info(entry)
        assert_safe_target_disk(disk)
        total_sectors = entry.size_bytes // SECTOR_SIZE
        align_bytes = ALIGN_1MIB_SECTORS * SECTOR_SIZE
        aligned_size = max(align_bytes, ((int(size_bytes) + align_bytes - 1) // align_bytes) * align_bytes)
        sectors = aligned_size // SECTOR_SIZE

        with entry.img_path.open("r+b") as fp:
            layout = read_gpt_layout(fp, total_sectors)
            if start_lba is not None:
                if start_lba % ALIGN_1MIB_SECTORS != 0:
                    raise DiskOperationError(f"Partition start_lba not 1 MiB aligned: {start_lba}")
                s_lba = int(start_lba)
                e_lba = s_lba + sectors - 1
                if s_lba < layout.first_usable_lba or e_lba > layout.last_usable_lba:
                    raise DiskOperationError(f"Requested partition out of GPT bounds: {name}")
                for existing in layout.slots.values():
                    if not (e_lba < existing.start_lba or s_lba > existing.end_lba):
                        raise DiskOperationError(f"Requested range overlaps partition {existing.name}")
                slot_idx = 3
                while slot_idx in layout.slots:
                    slot_idx += 1
            else:
                last_end = max([sp.end_lba for sp in layout.slots.values()], default=ALIGN_1MIB_SECTORS - 1)
                s_lba = ((last_end + 1 + ALIGN_1MIB_SECTORS - 1) // ALIGN_1MIB_SECTORS) * ALIGN_1MIB_SECTORS
                e_lba = s_lba + sectors - 1
                if e_lba > layout.last_usable_lba:
                    raise DiskOperationError(
                        f"Insufficient tail reserve space for {name} "
                        f"(need end_lba={e_lba}, last_usable={layout.last_usable_lba})"
                    )
                slot_idx = max(layout.slots.keys(), default=2) + 1
                if slot_idx < 3:
                    slot_idx = 3
            if slot_idx > GPT_ENTRY_COUNT:
                raise DiskOperationError("GPT partition table slots exhausted")

            spec = GptPartitionSpec(
                name=name[:36],
                type_guid=type_guid.upper(),
                start_lba=s_lba,
                end_lba=e_lba,
                attributes=0,
                unique_guid=str(uuid.uuid4()),
            )
            layout.slots[slot_idx] = spec
            write_gpt_layout(fp, total_sectors, layout)

        return PartitionInfo(
            index=slot_idx,
            start_lba=s_lba,
            sector_count=sectors,
            size_bytes=aligned_size,
            type_guid=type_guid.upper(),
            name=name[:36],
            fs_type="",
            label="",
            mountpoint=None,
        )

    def delete_gpt_partition(self, disk_id: str, part_index: int) -> None:
        if part_index < 3:
            raise DiskOperationError(f"Refusing to delete protected Ventoy partition {part_index}")
        entry = self._get_entry(disk_id)
        total_sectors = entry.size_bytes // SECTOR_SIZE
        with entry.img_path.open("r+b") as fp:
            layout = read_gpt_layout(fp, total_sectors)
            if part_index not in layout.slots:
                raise DiskOperationError(f"Partition {part_index} not found on {disk_id}")
            del layout.slots[part_index]
            write_gpt_layout(fp, total_sectors, layout)

    def get_partition_shrink_min_bytes(self, disk_id: str, part_index: int) -> int:
        raise NotImplementedError("NTFS shrink is not implemented in RawImageDiskBackend")

    def shrink_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, shrink_bytes: int
    ) -> Tuple[PartitionInfo, PartitionInfo]:
        raise NotImplementedError("NTFS shrink is not implemented in RawImageDiskBackend")

    def expand_ntfs_and_relocate_vtoyefi(
        self, disk_id: str, target_p2_end_lba: int
    ) -> Tuple[PartitionInfo, PartitionInfo]:
        raise NotImplementedError("NTFS expand is not implemented in RawImageDiskBackend")

    def set_gpt_partition_type(
        self,
        disk_id: str,
        part_index: int,
        type_guid: str,
        name: Optional[str] = None,
    ) -> None:
        entry = self._get_entry(disk_id)
        total_sectors = entry.size_bytes // SECTOR_SIZE
        with entry.img_path.open("r+b") as fp:
            layout = read_gpt_layout(fp, total_sectors)
            spec = layout.slots.get(part_index)
            if spec is None:
                raise DiskOperationError(f"Partition {part_index} not found on {disk_id}")
            spec.type_guid = type_guid.upper()
            if name is not None:
                spec.name = name[:36]
            write_gpt_layout(fp, total_sectors, layout)

    def format_fat32(
        self, disk_id: str, part_index: int, volume_label: str
    ) -> Optional[str]:
        entry, spec = self._get_partition_spec(disk_id, part_index)
        safe_lbl = _safe_fat_label(volume_label)
        if self.fat32_formatter == "python":
            with self.open_partition_raw_writer(disk_id, part_index) as writer:
                vol_uuid = format_fat32_stream(writer, spec.size_bytes, volume_label=safe_lbl)
                writer.flush()
            self.flush_disk(disk_id)
            return vol_uuid

        if not shutil.which("mkfs.vfat"):
            raise DiskOperationError("mkfs.vfat not found in PATH")
        with self._offset_loop(entry.img_path, spec.start_lba * SECTOR_SIZE, spec.size_bytes) as lp:
            _run_cmd(["mkfs.vfat", "-F", "32", "-n", safe_lbl, lp])
        with self.open_partition_raw_reader(disk_id, part_index) as raw_fp:
            reader = StreamFatReader(raw_fp)
            return reader.volume_uuid

    def mount_partition(self, disk_id: str, part_index: int) -> Path:
        key = (disk_id, part_index)
        with self._lock:
            existing = self._mounts.get(key)
            if existing is not None and existing.mount_dir.exists():
                return existing.mount_dir

        entry, spec = self._get_partition_spec(disk_id, part_index)
        with entry.img_path.open("rb") as fp:
            fs_type, _lbl, _uuid = self._probe_partition_fs(fp, spec)

        loop_dev = _run_cmd(
            [
                "losetup",
                "-f",
                "--show",
                "-o",
                str(spec.start_lba * SECTOR_SIZE),
                "--sizelimit",
                str(spec.size_bytes),
                str(entry.img_path),
            ]
        ).strip()
        if not loop_dev.startswith("/dev/loop"):
            raise DiskOperationError(f"Unexpected losetup output: {loop_dev!r}")

        mnt_dir = Path(tempfile.mkdtemp(prefix=f"lineboot_{disk_id}_p{part_index}_"))
        try:
            fs_up = fs_type.upper()
            if fs_up.startswith("FAT"):
                _run_cmd(
                    [
                        "mount",
                        "-t",
                        "vfat",
                        "-o",
                        "rw,umask=000,shortname=mixed,utf8",
                        loop_dev,
                        str(mnt_dir),
                    ]
                )
            elif fs_up == "NTFS":
                _run_cmd(["ntfs-3g", loop_dev, str(mnt_dir)])
            else:
                _run_cmd(["mount", loop_dev, str(mnt_dir)])
        except Exception:
            subprocess.run(["losetup", "-d", loop_dev], capture_output=True)
            shutil.rmtree(mnt_dir, ignore_errors=True)
            raise

        with self._lock:
            self._mounts[key] = _ActiveMount(loop_dev=loop_dev, mount_dir=mnt_dir)
        return mnt_dir

    def unmount_partition(
        self, disk_id: str, part_index: int, mount_path: Optional[Path] = None
    ) -> None:
        key = (disk_id, part_index)
        with self._lock:
            active = self._mounts.pop(key, None)
        if active is None:
            return
        try:
            subprocess.run(["sync"], capture_output=True)
            proc = subprocess.run(["umount", str(active.mount_dir)], capture_output=True, text=True)
            if proc.returncode != 0:
                subprocess.run(["umount", "-l", str(active.mount_dir)], capture_output=True)
        finally:
            subprocess.run(["losetup", "-d", active.loop_dev], capture_output=True)
            shutil.rmtree(active.mount_dir, ignore_errors=True)

    def write_raw_partition(
        self,
        disk_id: str,
        part_index: int,
        src_path: Path,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_event=None,
    ) -> int:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        src = Path(src_path)
        total = src.stat().st_size
        done = 0
        buf = bytearray(_CHUNK_SIZE)
        mv = memoryview(buf)
        with self.open_partition_raw_writer(disk_id, part_index) as writer, src.open("rb") as f_in:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Write cancelled")
                n = f_in.readinto(mv)
                if not n:
                    break
                writer.write(mv[:n])
                done += n
                if progress_cb is not None:
                    progress_cb(done, total)
            writer.flush()
        self.flush_disk(disk_id)
        return done

    @contextmanager
    def open_partition_raw_reader(self, disk_id: str, part_index: int):
        entry, spec = self._get_partition_spec(disk_id, part_index)
        with entry.img_path.open("rb") as fp:
            yield _FileSliceStream(fp, spec.start_lba * SECTOR_SIZE, spec.size_bytes, writable=False)

    @contextmanager
    def open_partition_raw_writer(self, disk_id: str, part_index: int):
        entry, spec = self._get_partition_spec(disk_id, part_index)
        with entry.img_path.open("r+b") as fp:
            yield _FileSliceStream(fp, spec.start_lba * SECTOR_SIZE, spec.size_bytes, writable=True)

    def flush_disk(self, disk_id: str) -> None:
        entry = self._get_entry(disk_id)
        with entry.img_path.open("r+b") as fp:
            fp.flush()
            os.fsync(fp.fileno())
