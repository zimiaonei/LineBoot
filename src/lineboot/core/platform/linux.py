from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from lineboot.core.models import DiskInfo, LocalVolumeInfo, PartitionInfo
from lineboot.core.platform.base import (
    DiskBackend,
    DiskOperationError,
    assert_safe_target_disk,
)
from lineboot.core.ventoy_native import install_ventoy_gpt_native
from lineboot.core.ventoy_provider import VentoyBundle

_CRITICAL_MOUNTS = frozenset({"/", "/boot", "/boot/efi", "/efi", "/home", "/usr", "/var"})
_CHUNK_SIZE = 4 * 1024 * 1024


def _parse_swap_devices(swaps_text: str) -> Set[str]:
    devices: Set[str] = set()
    for line in (swaps_text or "").splitlines()[1:]:
        parts = line.split()
        if parts and parts[0].startswith("/dev/"):
            devices.add(parts[0])
    return devices


def _node_has_critical_mount(node: dict, swap_devs: Set[str]) -> bool:
    dev_path = str(node.get("path") or f"/dev/{node.get('name', '')}")
    if dev_path in swap_devs:
        return True
    mp = str(node.get("mountpoint") or "")
    mps = node.get("mountpoints") or []
    all_mps = [mp] + [str(x) for x in mps if x]
    for m in all_mps:
        if m in _CRITICAL_MOUNTS or m == "[SWAP]":
            return True
    for child in node.get("children") or []:
        if _node_has_critical_mount(child, swap_devs):
            return True
    return False


def detect_system_backing_disks(lsblk_data: dict, swaps_text: str = "") -> Set[str]:
    """Return set of top-level disk names/paths backing /, /boot, /boot/efi, or swap."""
    swap_devs = _parse_swap_devices(swaps_text)
    blocked: Set[str] = set()
    for dev in lsblk_data.get("blockdevices") or []:
        if dev.get("type") != "disk":
            continue
        if _node_has_critical_mount(dev, swap_devs):
            name = str(dev.get("name") or "")
            path = str(dev.get("path") or f"/dev/{name}")
            if name:
                blocked.add(name)
            if path:
                blocked.add(path)
    return blocked


def parse_lsblk_usb_disks(lsblk_data: dict, swaps_text: str = "") -> List[DiskInfo]:
    """Parse lsblk --json -b output and return ONLY safe non-system removable USB disks."""
    blocked = detect_system_backing_disks(lsblk_data, swaps_text=swaps_text)
    out: List[DiskInfo] = []
    for dev in lsblk_data.get("blockdevices") or []:
        if dev.get("type") != "disk":
            continue
        name = str(dev.get("name") or "")
        path = str(dev.get("path") or f"/dev/{name}")
        if name in blocked or path in blocked:
            continue
        tran = str(dev.get("tran") or "").lower()
        rm = bool(dev.get("rm", False))
        if tran != "usb" and not (rm and tran in ("", "usb")):
            continue
        if tran != "usb":
            # Extra safety: require USB transport unless explicitly usb
            continue

        parts: List[PartitionInfo] = []
        for idx, child in enumerate(dev.get("children") or [], start=1):
            if child.get("type") != "part":
                continue
            cname = str(child.get("name") or "")
            part_num = idx
            digits = ""
            for ch in reversed(cname):
                if ch.isdigit():
                    digits = ch + digits
                else:
                    break
            if digits:
                part_num = int(digits)
            mps = child.get("mountpoints") or []
            mp = child.get("mountpoint") or (mps[0] if mps and mps[0] else None)
            parts.append(
                PartitionInfo(
                    index=part_num,
                    start_lba=int(child.get("start") or 0),
                    sector_count=int(child.get("size") or 0) // 512,
                    size_bytes=int(child.get("size") or 0),
                    type_guid=str(child.get("parttype") or "").upper(),
                    name=str(child.get("partlabel") or ""),
                    fs_type=str(child.get("fstype") or ""),
                    label=str(child.get("label") or ""),
                    mountpoint=str(mp) if mp else None,
                    uuid=str(child.get("uuid") or "") or None,
                )
            )
        out.append(
            DiskInfo(
                disk_id=f"linux-{name}",
                device_path=path,
                model=str(dev.get("model") or name).strip(),
                serial=str(dev.get("serial") or "").strip(),
                size_bytes=int(dev.get("size") or 0),
                bus_type="USB",
                is_removable_usb=True,
                is_system=False,
                is_boot=False,
                partitions=parts,
            )
        )
    return out


def parse_lsblk_backup_volumes(
    lsblk_data: dict,
    df_data: Dict[str, Tuple[int, int]],
) -> List[LocalVolumeInfo]:
    """Parse lsblk + df (mountpoint -> (total, free)) into LocalVolumeInfo candidates."""
    out: List[LocalVolumeInfo] = []
    for dev in lsblk_data.get("blockdevices") or []:
        if dev.get("type") != "disk":
            continue
        tran = str(dev.get("tran") or "").lower()
        is_fixed = tran != "usb" and not bool(dev.get("rm", False))
        disk_id = f"linux-{dev.get('name', '')}"
        nodes = [dev] + list(dev.get("children") or [])
        for node in nodes:
            mp = node.get("mountpoint")
            if not mp or mp == "[SWAP]":
                continue
            mp_str = str(mp)
            if mp_str not in df_data:
                continue
            total, free = df_data[mp_str]
            out.append(
                LocalVolumeInfo(
                    mountpoint=Path(mp_str),
                    disk_id=disk_id,
                    label=str(node.get("label") or ""),
                    total_bytes=total,
                    free_bytes=free,
                    is_system_drive=(mp_str in ("/", "/home")),
                    is_fixed=is_fixed,
                    is_readonly=bool(node.get("ro", False)),
                )
            )
    return out


def build_partition_create_cmd(
    device_path: str,
    part_index: int,
    start_mib: int,
    end_mib: int,
    type_guid: str,
    name: str,
    has_sgdisk: bool,
) -> List[str]:
    if has_sgdisk:
        return [
            "sgdisk",
            "-n",
            f"{part_index}:{start_mib}M:{end_mib}M",
            "-t",
            f"{part_index}:{type_guid}",
            "-c",
            f"{part_index}:{name[:36]}",
            device_path,
        ]
    # parted fallback (works out of the box on Kylin V10 / Loongnix even without gdisk)
    return [
        "parted",
        "-s",
        device_path,
        "mkpart",
        name[:36].replace(" ", "_"),
        f"{start_mib}MiB",
        f"{end_mib}MiB",
    ]


def _run_cmd(cmd: List[str], timeout: int = 120) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise DiskOperationError(f"命令失败 {' '.join(cmd)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def _part_device_path(disk_path: str, part_index: int) -> str:
    if disk_path[-1].isdigit():
        return f"{disk_path}p{part_index}"
    return f"{disk_path}{part_index}"


class LinuxDiskBackend(DiskBackend):
    """Cross-arch Linux backend (x86_64, aarch64, loongarch64, mips64el)."""

    def is_elevated(self) -> bool:
        return hasattr(os, "geteuid") and os.geteuid() == 0

    def _query_lsblk(self) -> dict:
        out = _run_cmd(
            [
                "lsblk",
                "--json",
                "-b",
                "-o",
                "NAME,PATH,TYPE,TRAN,RM,RO,SIZE,MODEL,SERIAL,MOUNTPOINT,MOUNTPOINTS,PARTTYPE,PARTLABEL,FSTYPE,LABEL,UUID,START",
            ]
        )
        return json.loads(out)

    def list_usb_disks(self) -> List[DiskInfo]:
        data = self._query_lsblk()
        swaps_text = ""
        swaps_path = Path("/proc/swaps")
        if swaps_path.exists():
            swaps_text = swaps_path.read_text(encoding="utf-8", errors="ignore")
        return parse_lsblk_usb_disks(data, swaps_text=swaps_text)

    def get_disk_info(self, disk_id: str) -> DiskInfo:
        for d in self.list_usb_disks():
            if d.disk_id == disk_id:
                return d
        raise DiskOperationError(f"未找到安全的 USB 目标盘: {disk_id}")

    def list_local_backup_volumes(self) -> List[LocalVolumeInfo]:
        data = self._query_lsblk()
        df_data: Dict[str, Tuple[int, int]] = {}
        for dev in data.get("blockdevices") or []:
            for node in [dev] + list(dev.get("children") or []):
                mp = node.get("mountpoint")
                if mp and mp != "[SWAP]":
                    try:
                        usage = shutil.disk_usage(str(mp))
                        df_data[str(mp)] = (usage.total, usage.free)
                    except OSError:
                        pass
        return parse_lsblk_backup_volumes(data, df_data)

    def read_partition_header(
        self, disk_id: str, partition: PartitionInfo, num_bytes: int = 4096
    ) -> bytes:
        disk = self.get_disk_info(disk_id)
        pdev = _part_device_path(disk.device_path, partition.index)
        try:
            with open(pdev, "rb") as fp:
                return fp.read(num_bytes)
        except OSError:
            return b""

    def _unmount_all_partitions(self, disk: DiskInfo) -> None:
        for p in disk.partitions:
            if p.mountpoint:
                subprocess.run(["umount", p.mountpoint], capture_output=True)

    def install_ventoy_gpt(
        self,
        disk_id: str,
        reserve_mb: int,
        bundle: VentoyBundle,
        progress_cb: Optional[Callable[[float, str], None]] = None,
    ) -> None:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        self._unmount_all_partitions(disk)
        machine = platform.machine().lower()

        if progress_cb:
            progress_cb(0.1, f"正在安装 Ventoy GPT ({machine})")

        if "loongarch" in machine or not bundle.has_linux_script:
            def fmt_p1(_spec) -> None:
                subprocess.run(["partprobe", disk.device_path], capture_output=True)
                subprocess.run(["udevadm", "settle"], capture_output=True)
                p1_dev = _part_device_path(disk.device_path, 1)
                if shutil.which("mkfs.exfat"):
                    _run_cmd(["mkfs.exfat", "-L", "Ventoy", p1_dev])
                elif shutil.which("mkfs.ntfs"):
                    _run_cmd(["mkfs.ntfs", "-Q", "-L", "Ventoy", p1_dev])
                else:
                    _run_cmd(["mkfs.vfat", "-F", "32", "-n", "VENTOY", p1_dev])

            install_ventoy_gpt_native(
                Path(disk.device_path),
                disk.size_bytes,
                reserve_mb=int(max(0, reserve_mb)),
                bundle=bundle,
                format_part1_cb=fmt_p1,
            )
        else:
            cmd = [
                "sh",
                str(bundle.root_dir / "Ventoy2Disk.sh"),
                "-I",
                "-g",
                "-r",
                str(int(max(0, reserve_mb))),
                disk.device_path,
            ]
            proc = subprocess.run(
                cmd,
                input="y\ny\n",
                cwd=str(bundle.root_dir),
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode != 0:
                raise DiskOperationError(f"Ventoy2Disk.sh 失败: {proc.stderr.strip() or proc.stdout.strip()}")
            subprocess.run(["udevadm", "settle"], capture_output=True)
        if progress_cb:
            progress_cb(1.0, "Ventoy GPT 安装完成")

    def toggle_vtoyefi_arm64(self, disk_id: str, disable: bool) -> bool:
        mp = self.mount_partition(disk_id, 2)
        try:
            efi_dir = mp / "EFI" / "BOOT"
            active = efi_dir / "BOOTAA64.EFI"
            disabled = efi_dir / "BOOTAA64.EFI.disabled"
            if disable:
                if active.exists():
                    if disabled.exists():
                        disabled.unlink()
                    active.rename(disabled)
                return True
            if disabled.exists():
                if active.exists():
                    active.unlink()
                disabled.rename(active)
            return True
        finally:
            self.unmount_partition(disk_id, 2, mp)

    def get_vtoyefi_arm64_disabled(self, disk_id: str) -> bool:
        mp = self.mount_partition(disk_id, 2)
        try:
            efi_dir = mp / "EFI" / "BOOT"
            return (efi_dir / "BOOTAA64.EFI.disabled").exists() and not (
                efi_dir / "BOOTAA64.EFI"
            ).exists()
        finally:
            self.unmount_partition(disk_id, 2, mp)

    def create_gpt_partition(
        self, disk_id: str, size_bytes: int, type_guid: str, name: str
    ) -> PartitionInfo:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        next_idx = max([p.index for p in disk.partitions], default=0) + 1
        last_end_bytes = max([(p.start_lba + p.sector_count) * 512 for p in disk.partitions], default=1048576)
        start_mib = (last_end_bytes + 1048576 - 1) // 1048576
        size_mib = max(1, (size_bytes + 1048576 - 1) // 1048576)
        end_mib = start_mib + size_mib
        has_sgdisk = shutil.which("sgdisk") is not None
        cmd = build_partition_create_cmd(
            disk.device_path, next_idx, start_mib, end_mib, type_guid, name, has_sgdisk=has_sgdisk
        )
        _run_cmd(cmd)
        if not has_sgdisk and type_guid.upper() == "C12A7328-F81F-11D2-BA4B-00A0C93EC93B":
            _run_cmd(["parted", "-s", disk.device_path, "set", str(next_idx), "esp", "on"])
        subprocess.run(["partprobe", disk.device_path], capture_output=True)
        subprocess.run(["udevadm", "settle"], capture_output=True)
        return PartitionInfo(
            index=next_idx,
            start_lba=start_mib * 2048,
            sector_count=size_mib * 2048,
            size_bytes=size_mib * 1048576,
            type_guid=type_guid.upper(),
            name=name[:36],
            fs_type="RAW",
            label="",
            mountpoint=None,
        )

    def set_gpt_partition_type(
        self, disk_id: str, part_index: int, type_guid: str, name: Optional[str] = None
    ) -> None:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        if shutil.which("sgdisk"):
            cmd = ["sgdisk", "-t", f"{part_index}:{type_guid}"]
            if name is not None:
                cmd.extend(["-c", f"{part_index}:{name[:36]}"])
            cmd.append(disk.device_path)
            _run_cmd(cmd)
        elif type_guid.upper() == "C12A7328-F81F-11D2-BA4B-00A0C93EC93B":
            _run_cmd(["parted", "-s", disk.device_path, "set", str(part_index), "esp", "on"])
        else:
            _run_cmd(["parted", "-s", disk.device_path, "set", str(part_index), "esp", "off"])
        subprocess.run(["udevadm", "settle"], capture_output=True)

    def format_fat32(self, disk_id: str, part_index: int, volume_label: str) -> Optional[str]:
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        pdev = _part_device_path(disk.device_path, part_index)
        safe_lbl = (volume_label or "LINEBOOT")[:11]
        _run_cmd(["mkfs.vfat", "-F", "32", "-n", safe_lbl, pdev])
        try:
            return _run_cmd(["blkid", "-s", "UUID", "-o", "value", pdev]).strip() or None
        except DiskOperationError:
            return None

    def mount_partition(self, disk_id: str, part_index: int) -> Path:
        disk = self.get_disk_info(disk_id)
        for p in disk.partitions:
            if p.index == part_index and p.mountpoint:
                return Path(p.mountpoint)
        pdev = _part_device_path(disk.device_path, part_index)
        mnt = Path(tempfile.mkdtemp(prefix=f"lineboot_mnt_{disk_id}_p{part_index}_"))
        _run_cmd(["mount", pdev, str(mnt)])
        return mnt

    def unmount_partition(
        self, disk_id: str, part_index: int, mount_path: Optional[Path] = None
    ) -> None:
        if mount_path is None:
            return
        subprocess.run(["sync"], capture_output=True)
        subprocess.run(["umount", str(mount_path)], capture_output=True)
        if str(mount_path).startswith(tempfile.gettempdir()):
            try:
                mount_path.rmdir()
            except OSError:
                pass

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
        pdev = _part_device_path(disk.device_path, part_index)
        src = Path(src_path)
        total = src.stat().st_size
        done = 0
        with src.open("rb") as f_in, open(pdev, "wb") as f_out:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("写入已取消")
                buf = f_in.read(_CHUNK_SIZE)
                if not buf:
                    break
                f_out.write(buf)
                done += len(buf)
                if progress_cb:
                    progress_cb(done, total)
            f_out.flush()
            os.fsync(f_out.fileno())
        return done

    @contextmanager
    def open_partition_raw_reader(self, disk_id: str, part_index: int):
        disk = self.get_disk_info(disk_id)
        pdev = _part_device_path(disk.device_path, part_index)
        with open(pdev, "rb") as fp:
            yield fp

    @contextmanager
    def open_partition_raw_writer(self, disk_id: str, part_index: int):
        disk = self.get_disk_info(disk_id)
        assert_safe_target_disk(disk)
        pdev = _part_device_path(disk.device_path, part_index)
        with open(pdev, "wb") as fp:
            yield fp
            fp.flush()
            os.fsync(fp.fileno())

    def flush_disk(self, disk_id: str) -> None:
        _ = self.get_disk_info(disk_id)
        subprocess.run(["sync"], capture_output=True)
