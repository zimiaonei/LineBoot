from __future__ import annotations

import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from lineboot.core.backup_manager import (
    BackupVerificationError,
    execute_verified_backup,
    scan_disk_data,
)
from lineboot.core.boot_diag import (
    install_tail_boot_logging,
    seed_ventoy_log_dir,
)
from lineboot.core.fat32_tools import (
    inject_same_arch_chainload_entries,
    make_unique_fat32_label,
    patch_grub_cfg_for_fat32,
    write_split_boot_stub_grub_cfg,
    write_vtoyefi_bridge_grub_cfg,
)
from lineboot.core.fat_reader import StreamFatReader
from lineboot.core.iso_inspector import (
    GPT_TYPE_BASIC_DATA,
    GPT_TYPE_ESP,
    extract_eltorito_efi,
    extract_iso_to_dir,
)
from lineboot.core.models import (
    BackupDecision,
    BackupReceipt,
    CpuArch,
    DiskScanReport,
    IsoInfo,
    PartitionInfo,
    PlannedPartition,
    TailWriteMode,
    TaskProgress,
    TaskResult,
    TaskStatus,
)
from lineboot.core.planner import plan_disk_layout
from lineboot.core.platform.base import DiskBackend, assert_safe_target_disk
from lineboot.core.ventoy_provider import VentoyBundle

_COPY_CHUNK = 8 * 1024 * 1024
_VTOYEFI_HEADROOM_BYTES = 256 * 1024

_VTOYEFI_RECLAIM_TIERS = (
    (
        "MIPS64",
        (
            "EFI/BOOT/BOOTMIPS.EFI",
            "ventoy/ventoy_mips64.cpio",
        ),
        (
            "grub/mips64el-efi",
        ),
    ),
    (
        "IA32",
        (
            "EFI/BOOT/BOOTIA32.EFI",
            "EFI/BOOT/grubia32.efi",
            "EFI/BOOT/grubia32_real.efi",
            "EFI/BOOT/mmia32.efi",
            "ventoy/ventoy_ia32.efi",
            "ventoy/iso9660_ia32.efi",
            "ventoy/udf_ia32.efi",
            "ventoy/vtoyutil_ia32.efi",
            "ventoy/wimboot.i386.efi.xz",
            "tool/mount.exfat-fuse_i386",
        ),
        (
            "grub/i386-efi",
        ),
    ),
)


def _find_rel_ci(root: Path, rel: str) -> Optional[Path]:
    cur = Path(root)
    for part in rel.replace("\\", "/").strip("/").split("/"):
        if not part:
            continue
        if not cur.exists() or not cur.is_dir():
            return None
        low = part.lower()
        nxt: Optional[Path] = None
        for child in cur.iterdir():
            if child.name.lower() == low:
                nxt = child
                break
        if nxt is None:
            return None
        cur = nxt
    return cur


def _reclaim_vtoyefi_space(
    vtoy_mnt: Path,
    needed_bytes: int,
    log_fn: Callable[[str], None],
) -> int:
    """Reclaim unused MIPS64/IA32 files on VTOYEFI only when free space is below needed_bytes."""
    free_now = shutil.disk_usage(str(vtoy_mnt)).free
    if free_now >= needed_bytes:
        return free_now

    for tier_name, rel_files, rel_dirs in _VTOYEFI_RECLAIM_TIERS:
        free_now = shutil.disk_usage(str(vtoy_mnt)).free
        if free_now >= needed_bytes:
            break
        removed = 0
        for rel_f in rel_files:
            target = _find_rel_ci(vtoy_mnt, rel_f)
            if target is not None and target.is_file():
                try:
                    target.unlink()
                    removed += 1
                except OSError:
                    pass
        for rel_d in rel_dirs:
            target_d = _find_rel_ci(vtoy_mnt, rel_d)
            if target_d is not None and target_d.is_dir():
                try:
                    shutil.rmtree(str(target_d))
                    removed += 1
                except OSError:
                    pass
        free_now = shutil.disk_usage(str(vtoy_mnt)).free
        if removed > 0:
            log_fn(
                f"VTOYEFI 空间不足，已按需清理未使用的 {tier_name} 引导资源 "
                f"({removed} 项，当前可用 {free_now / (1024 * 1024):.2f} MiB)"
            )
    return shutil.disk_usage(str(vtoy_mnt)).free


def _find_child_ci(parent: Path, name: str, want_dir: bool = False) -> Optional[Path]:
    if not parent.exists() or not parent.is_dir():
        return None
    low = name.lower()
    for child in parent.iterdir():
        if child.name.lower() == low:
            if want_dir and child.is_dir():
                return child
            if not want_dir and child.is_file():
                return child
    return None


def _ensure_efi_boot_dir(mnt: Path) -> Path:
    efi_dir = _find_child_ci(mnt, "EFI", want_dir=True)
    if efi_dir is None:
        efi_dir = mnt / "EFI"
        efi_dir.mkdir(parents=True, exist_ok=True)
    boot_dir = _find_child_ci(efi_dir, "BOOT", want_dir=True)
    if boot_dir is None:
        boot_dir = efi_dir / "BOOT"
        boot_dir.mkdir(parents=True, exist_ok=True)
    return boot_dir


def _copy_if_distinct(src: Path, dst: Path) -> None:
    try:
        if dst.exists() and os.path.samefile(str(src), str(dst)):
            return
    except OSError:
        pass
    if src.resolve() == dst.resolve():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(src), str(dst))


def _ensure_arch_efi_boot_files(mnt: Path, iso: IsoInfo, arch: CpuArch) -> Optional[Path]:
    """Ensure removable EFI binary exists (plus dual LoongArch64 names) using ISO's original signed file."""
    expected_map = {
        CpuArch.LOONGARCH64: ("BOOTLOONGARCH64.EFI", "BOOTLOONGARCH.EFI"),
        CpuArch.ARM64: ("BOOTAA64.EFI",),
        CpuArch.X86_64: ("BOOTX64.EFI",),
    }
    expected_names = expected_map.get(arch, ())
    efi_boot_dir = _find_child_ci(_find_child_ci(mnt, "EFI", want_dir=True) or mnt / "__none__", "BOOT", want_dir=True)
    has_expected = False
    if efi_boot_dir is not None and expected_names:
        has_expected = any(
            _find_child_ci(efi_boot_dir, name, want_dir=False) is not None for name in expected_names
        )
    elif efi_boot_dir is not None:
        has_expected = any(
            c.is_file() and c.name.lower().endswith(".efi") for c in efi_boot_dir.iterdir()
        )

    if iso.efi_in_eltorito or not has_expected:
        extract_eltorito_efi(iso.path, mnt)

    efi_boot_dir = _ensure_efi_boot_dir(mnt)
    efi_root = efi_boot_dir.parent

    if arch == CpuArch.LOONGARCH64:
        src = _find_child_ci(efi_boot_dir, "BOOTLOONGARCH64.EFI", want_dir=False)
        if src is None:
            src = _find_child_ci(efi_boot_dir, "BOOTLOONGARCH.EFI", want_dir=False)
        if src is None:
            for item in efi_root.rglob("*"):
                if item.is_file() and item.name.lower() == "grubloongarch64.efi":
                    src = item
                    break
        if src is None:
            return None
        primary = efi_boot_dir / "BOOTLOONGARCH64.EFI"
        legacy = efi_boot_dir / "BOOTLOONGARCH.EFI"
        _copy_if_distinct(src, primary)
        _copy_if_distinct(src, legacy)
        return primary

    if arch == CpuArch.ARM64:
        target = efi_boot_dir / "BOOTAA64.EFI"
        existing = _find_child_ci(efi_boot_dir, "BOOTAA64.EFI", want_dir=False)
        if existing is None:
            for item in efi_root.rglob("*"):
                if item.is_file() and item.name.lower() == "grubaa64.efi":
                    _copy_if_distinct(item, target)
                    return target
        return existing

    if arch == CpuArch.X86_64:
        target = efi_boot_dir / "BOOTX64.EFI"
        existing = _find_child_ci(efi_boot_dir, "BOOTX64.EFI", want_dir=False)
        if existing is None:
            for item in efi_root.rglob("*"):
                if item.is_file() and item.name.lower() == "grubx64.efi":
                    _copy_if_distinct(item, target)
                    return target
        return existing

    return None


def _read_loongarch_bridge_payload(
    backend: DiskBackend,
    disk_id: str,
    part_index: int,
) -> Tuple[Optional[bytes], Optional[bytes], Optional[str]]:
    """Read (boot_efi_bytes, companion_grub_efi_bytes, marker_filename) from first LoongArch64 ESP."""
    def _from_stream() -> Tuple[Optional[bytes], Optional[bytes], Optional[str]]:
        with backend.open_partition_raw_reader(disk_id, part_index) as raw_fp:
            reader = StreamFatReader(raw_fp)
            entries = reader.list_dir("EFI/BOOT")
            efi_bytes: Optional[bytes] = None
            comp_bytes: Optional[bytes] = None
            marker_name: Optional[str] = None
            by_low = {name.lower(): (name, sz) for name, is_d, _sc, sz in entries if not is_d}
            for cand in ("bootloongarch64.efi", "bootloongarch.efi"):
                if cand in by_low:
                    efi_bytes = reader.read_path(f"EFI/BOOT/{by_low[cand][0]}")
                    if efi_bytes:
                        break
            if "grubloongarch64.efi" in by_low:
                comp_bytes = reader.read_path(f"EFI/BOOT/{by_low['grubloongarch64.efi'][0]}")
            for low_name, (orig_name, _sz) in sorted(by_low.items()):
                if low_name.startswith(".lb_marker_"):
                    marker_name = orig_name
                    break
            return efi_bytes, comp_bytes, marker_name

    try:
        efi_b, comp_b, mk = _from_stream()
        if efi_b is not None:
            return efi_b, comp_b, mk
    except Exception:
        pass

    mp = backend.mount_partition(disk_id, part_index)
    try:
        efi_dir = _find_child_ci(mp, "EFI", want_dir=True)
        efi_boot = _find_child_ci(efi_dir, "BOOT", want_dir=True) if efi_dir is not None else None
        if efi_boot is None:
            return None, None, None
        efi_src = _find_child_ci(efi_boot, "BOOTLOONGARCH64.EFI", want_dir=False)
        if efi_src is None:
            efi_src = _find_child_ci(efi_boot, "BOOTLOONGARCH.EFI", want_dir=False)
        efi_bytes = efi_src.read_bytes() if efi_src is not None else None
        comp_src = _find_child_ci(efi_boot, "grubloongarch64.efi", want_dir=False)
        comp_bytes = comp_src.read_bytes() if comp_src is not None else None
        marker_name = None
        for item in sorted(efi_boot.iterdir(), key=lambda x: x.name.lower()):
            if item.is_file() and item.name.lower().startswith(".lb_marker_"):
                marker_name = item.name
                break
        return efi_bytes, comp_bytes, marker_name
    finally:
        backend.unmount_partition(disk_id, part_index, mp)


def copy_file_verified(
    src: Path,
    dst: Path,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_event=None,
) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    total = src.stat().st_size
    done = 0
    buf = bytearray(_COPY_CHUNK)
    mv = memoryview(buf)
    last_emit = 0.0
    with src.open("rb") as f_in, dst.open("wb") as f_out:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("任务已取消")
            n = f_in.readinto(mv)
            if not n:
                break
            f_out.write(mv[:n])
            done += n
            if progress_cb is not None:
                now = time.monotonic()
                if (now - last_emit) >= 0.05 or done >= total:
                    progress_cb(done, total)
                    last_emit = now
        f_out.flush()
        os.fsync(f_out.fileno())
    if dst.stat().st_size != total:
        raise RuntimeError(f"镜像拷贝校验失败: {dst.name} ({dst.stat().st_size} != {total})")
    return done


_copy_file_verified = copy_file_verified


def write_planned_tail_partition(
    backend: DiskBackend,
    disk_id: str,
    part_plan: PlannedPartition,
    used_fat_labels: set,
    start_lba: Optional[int] = None,
    enable_boot_logging: bool = True,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_event=None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[PartitionInfo, Optional[Tuple[int, str, str, str]]]:
    """Create and populate one planned tail partition; return (created_part, optional_boot_entry)."""
    iso = part_plan.source_image
    if iso is None:
        raise ValueError(f"分区计划缺少源镜像: {part_plan.name}")

    def _log(msg: str) -> None:
        if log_cb is not None:
            log_cb(msg)

    boot_entry: Optional[Tuple[int, str, str, str]] = None
    if part_plan.role == "tail_fat32":
        created = backend.create_gpt_partition(
            disk_id, part_plan.size_bytes, GPT_TYPE_BASIC_DATA, part_plan.name, start_lba=start_lba
        )
        fat_lbl = make_unique_fat32_label(part_plan.name, used_fat_labels)
        vol_uuid = backend.format_fat32(disk_id, created.index, fat_lbl)
        mnt = backend.mount_partition(disk_id, created.index)
        try:
            extract_iso_to_dir(
                iso.path,
                mnt,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            _ensure_arch_efi_boot_files(mnt, iso, part_plan.arch)
            patch_grub_cfg_for_fat32(mnt, iso.volume_label, fat_lbl, volume_uuid=vol_uuid)
            if enable_boot_logging:
                install_tail_boot_logging(
                    mnt,
                    part_plan.name,
                    part_plan.arch,
                    TailWriteMode.FAT32_EXTRACT,
                    iso_volume_label=iso.volume_label,
                    enable_initrd_overlay=True,
                )
        finally:
            backend.unmount_partition(disk_id, created.index, mnt)
        backend.set_gpt_partition_type(disk_id, created.index, GPT_TYPE_ESP, part_plan.name)
        if part_plan.is_boot_entry and part_plan.efi_rel_path:
            boot_entry = (created.index, part_plan.name, vol_uuid or fat_lbl, part_plan.efi_rel_path)
        _log(f"[{disk_id}] FAT32 独立分区完成: {part_plan.name} (已设 ESP)")
        return created, boot_entry

    if part_plan.role == "tail_boot_stub":
        created = backend.create_gpt_partition(
            disk_id, part_plan.size_bytes, GPT_TYPE_BASIC_DATA, part_plan.name, start_lba=start_lba
        )
        fat_lbl = make_unique_fat32_label(part_plan.name, used_fat_labels)
        vol_uuid = backend.format_fat32(disk_id, created.index, fat_lbl)
        mnt = backend.mount_partition(disk_id, created.index)
        try:
            extract_iso_to_dir(
                iso.path,
                mnt,
                only_prefixes=["EFI", "efi", "boot/grub", "BOOT/GRUB"],
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            _ensure_arch_efi_boot_files(mnt, iso, part_plan.arch)
            write_split_boot_stub_grub_cfg(
                mnt,
                iso.volume_label,
                fallback_kernel_path=iso.kernel_hint_path,
                enable_save_env=False,
                has_loadenv_mod=False,
            )
            if enable_boot_logging:
                install_tail_boot_logging(
                    mnt,
                    part_plan.name,
                    part_plan.arch,
                    TailWriteMode.SPLIT_BOOT_RAW_ISO,
                    iso_volume_label=iso.volume_label,
                    enable_initrd_overlay=False,
                    fallback_kernel_path=iso.kernel_hint_path,
                )
        finally:
            backend.unmount_partition(disk_id, created.index, mnt)
        backend.set_gpt_partition_type(disk_id, created.index, GPT_TYPE_ESP, part_plan.name)
        if part_plan.is_boot_entry and part_plan.efi_rel_path:
            boot_entry = (created.index, part_plan.name, vol_uuid or fat_lbl, part_plan.efi_rel_path)
        _log(f"[{disk_id}] 64MB 引导小分区完成: {part_plan.name}")
        return created, boot_entry

    if part_plan.role in ("tail_raw_iso", "tail_raw_img"):
        created = backend.create_gpt_partition(
            disk_id, part_plan.size_bytes, part_plan.type_guid, part_plan.name, start_lba=start_lba
        )
        backend.write_raw_partition(
            disk_id, created.index, iso.path, progress_cb=progress_cb, cancel_event=cancel_event
        )
        backend.set_gpt_partition_type(disk_id, created.index, part_plan.type_guid, part_plan.name)
        _log(f"[{disk_id}] RAW 分区直写完成: {part_plan.name}")
        return created, None

    raise ValueError(f"未知的独立分区角色: {part_plan.role}")


_VTOYEFI_BRIDGE_MARKER = "# Generated by LineBoot: bridge VTOYEFI"


def install_vtoyefi_loongarch_bridge(
    backend: DiskBackend,
    disk_id: str,
    first_la_part_index: int,
    fallback_token: Optional[str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    """Install original signed LoongArch64 EFI + bridge grub.cfg onto VTOYEFI (Part 2) atomically."""
    def _log(msg: str) -> None:
        if log_cb is not None:
            log_cb(msg)

    try:
        efi_bytes, comp_bytes, marker_name = _read_loongarch_bridge_payload(
            backend, disk_id, first_la_part_index
        )
        if not efi_bytes:
            return False
        vtoy_mnt = backend.mount_partition(disk_id, 2)
        try:
            efi_boot_dir = _ensure_efi_boot_dir(vtoy_mnt)
            if comp_bytes:
                candidate_plans: List[List[Tuple[str, bytes]]] = [
                    [
                        ("BOOTLOONGARCH64.EFI", efi_bytes),
                        ("BOOTLOONGARCH.EFI", efi_bytes),
                        ("grubloongarch64.efi", comp_bytes),
                    ],
                    [
                        ("BOOTLOONGARCH64.EFI", efi_bytes),
                        ("grubloongarch64.efi", comp_bytes),
                    ],
                ]
            else:
                candidate_plans = [
                    [
                        ("BOOTLOONGARCH64.EFI", efi_bytes),
                        ("BOOTLOONGARCH.EFI", efi_bytes),
                    ],
                    [
                        ("BOOTLOONGARCH64.EFI", efi_bytes),
                    ],
                ]

            def _plan_needed_free(plan: List[Tuple[str, bytes]]) -> int:
                total_write = sum(len(blob) for _name, blob in plan)
                reusable = 0
                for name, _blob in plan:
                    existing = _find_child_ci(efi_boot_dir, name, want_dir=False)
                    if existing is not None:
                        try:
                            reusable += existing.stat().st_size
                        except OSError:
                            pass
                return max(0, total_write + _VTOYEFI_HEADROOM_BYTES - reusable)

            top_needed = _plan_needed_free(candidate_plans[0])
            free_bytes = shutil.disk_usage(str(vtoy_mnt)).free
            if free_bytes < top_needed:
                free_bytes = _reclaim_vtoyefi_space(
                    vtoy_mnt,
                    top_needed,
                    lambda m: _log(f"[{disk_id}] {m}"),
                )

            chosen_plan: Optional[List[Tuple[str, bytes]]] = None
            for plan in candidate_plans:
                if free_bytes >= _plan_needed_free(plan):
                    chosen_plan = plan
                    break

            if chosen_plan is None:
                min_req = _plan_needed_free(candidate_plans[-1])
                _log(
                    f"[{disk_id}] VTOYEFI 剩余空间不足 "
                    f"({free_bytes / (1024 * 1024):.2f} MiB < 所需 {min_req / (1024 * 1024):.2f} MiB)，"
                    "已放弃写入龙芯引导桥接以避免残留孤立 shim"
                )
                return False

            written_paths: List[Path] = []
            bridge_cfgs: List[Path] = []
            try:
                for target_name, blob in chosen_plan:
                    target = efi_boot_dir / target_name
                    existing = _find_child_ci(efi_boot_dir, target_name, want_dir=False)
                    if existing is not None and existing != target:
                        existing.unlink()
                    written_paths.append(target)
                    target.write_bytes(blob)
                bridge_cfgs = write_vtoyefi_bridge_grub_cfg(
                    vtoy_mnt,
                    marker_filename=marker_name,
                    fallback_token=fallback_token,
                )
            except Exception:
                for p in bridge_cfgs + written_paths:
                    try:
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass
                raise

            _log(f"[{disk_id}] 已向 VTOYEFI 写入龙芯引导桥接 (兼容仅扫描首个 ESP 的昆仑 BIOS)")
            return True
        finally:
            backend.unmount_partition(disk_id, 2, vtoy_mnt)
    except Exception as exc:
        _log(f"[{disk_id}] 警告: VTOYEFI 龙芯引导桥接跳过 ({exc})")
        return False


def remove_vtoyefi_loongarch_bridge(
    backend: DiskBackend,
    disk_id: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    """Remove LineBoot-installed LoongArch64 bridge files from VTOYEFI (Part 2) safely."""
    def _log(msg: str) -> None:
        if log_cb is not None:
            log_cb(msg)

    try:
        vtoy_mnt = backend.mount_partition(disk_id, 2)
        try:
            removed = 0
            for rel_efi in (
                "EFI/BOOT/BOOTLOONGARCH64.EFI",
                "EFI/BOOT/BOOTLOONGARCH.EFI",
                "EFI/BOOT/grubloongarch64.efi",
            ):
                target = _find_rel_ci(vtoy_mnt, rel_efi)
                if target is not None and target.is_file():
                    target.unlink()
                    removed += 1
            for rel_cfg in ("EFI/BOOT/grub.cfg", "boot/grub/grub.cfg"):
                target_cfg = _find_rel_ci(vtoy_mnt, rel_cfg)
                if target_cfg is not None and target_cfg.is_file():
                    try:
                        txt = target_cfg.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    if _VTOYEFI_BRIDGE_MARKER in txt:
                        target_cfg.unlink()
                        removed += 1
            if removed > 0:
                _log(f"[{disk_id}] 已清理 VTOYEFI 中的龙芯引导桥接 ({removed} 项)")
                return True
            return False
        finally:
            backend.unmount_partition(disk_id, 2, vtoy_mnt)
    except Exception as exc:
        _log(f"[{disk_id}] 警告: 清理 VTOYEFI 龙芯引导桥接跳过 ({exc})")
        return False


class MixFlashEngine:
    """Concurrent multi-USB hybrid flash engine (Ventoy main + tail multi-partition)."""

    def __init__(
        self,
        backend: DiskBackend,
        ventoy_bundle: VentoyBundle,
        max_workers: int = 4,
    ) -> None:
        self.backend = backend
        self.ventoy_bundle = ventoy_bundle
        self.max_workers = max(1, min(8, int(max_workers)))

    def _emit(
        self,
        progress_cb: Optional[Callable[[TaskProgress], None]],
        disk_id: str,
        status: TaskStatus,
        progress: float,
        message: str,
        bytes_done: int = 0,
        bytes_total: int = 0,
    ) -> None:
        if progress_cb is not None:
            progress_cb(
                TaskProgress(
                    disk_id=disk_id,
                    status=status,
                    progress=max(0.0, min(1.0, progress)),
                    message=message,
                    bytes_done=bytes_done,
                    bytes_total=bytes_total,
                )
            )

    def _log(self, log_cb: Optional[Callable[[str], None]], msg: str) -> None:
        if log_cb is not None:
            log_cb(msg)

    def _install_vtoyefi_loongarch_bridge(
        self,
        disk_id: str,
        first_la_part_index: int,
        fallback_token: Optional[str],
        log_cb: Optional[Callable[[str], None]],
    ) -> bool:
        return install_vtoyefi_loongarch_bridge(
            self.backend,
            disk_id,
            first_la_part_index,
            fallback_token=fallback_token,
            log_cb=log_cb,
        )

    def _run_backups(
        self,
        disk_ids: List[str],
        backup_decision: BackupDecision,
        progress_cb: Optional[Callable[[TaskProgress], None]],
        log_cb: Optional[Callable[[str], None]],
        cancel_event=None,
    ) -> Tuple[List[str], Dict[str, TaskResult], Dict[str, BackupReceipt]]:
        healthy_ids: List[str] = []
        failed_results: Dict[str, TaskResult] = {}
        receipts: Dict[str, BackupReceipt] = {}

        if backup_decision.mode not in ("auto", "custom") or backup_decision.dest_folder is None:
            return list(disk_ids), failed_results, receipts

        dest_folder = Path(backup_decision.dest_folder)
        for did in disk_ids:
            if cancel_event is not None and cancel_event.is_set():
                failed_results[did] = TaskResult(did, TaskStatus.CANCELLED, "已取消")
                continue
            disk = self.backend.get_disk_info(did)
            assert_safe_target_disk(disk)
            report: DiskScanReport = scan_disk_data(self.backend, disk)
            if not report.has_readable_data:
                healthy_ids.append(did)
                continue
            self._emit(progress_cb, did, TaskStatus.BACKING_UP, 0.05, "正在备份原有 U 盘数据…")
            self._log(log_cb, f"[{did}] 开始备份 {report.total_files} 个文件到 {dest_folder}")
            try:
                def _bp(_d: str, done_b: int, tot_b: int, fname: str) -> None:
                    frac = 0.05 + 0.10 * (done_b / tot_b if tot_b > 0 else 1.0)
                    self._emit(progress_cb, did, TaskStatus.BACKING_UP, frac, f"备份: {fname}", done_b, tot_b)

                res_list = execute_verified_backup(
                    [report],
                    dest_folder / did,
                    progress_cb=_bp,
                    cancel_event=cancel_event,
                )
                receipts[did] = res_list[0]
                healthy_ids.append(did)
                self._log(log_cb, f"[{did}] 备份校验通过 ({res_list[0].files_copied} 个文件)")
            except InterruptedError:
                failed_results[did] = TaskResult(did, TaskStatus.CANCELLED, "备份已取消，未擦除 U 盘")
            except (BackupVerificationError, Exception) as exc:
                msg = f"备份失败，已中止擦盘以保护原数据: {exc}"
                self._log(log_cb, f"[{did}] {msg}")
                self._emit(progress_cb, did, TaskStatus.FAILED, 0.0, msg)
                failed_results[did] = TaskResult(did, TaskStatus.FAILED, msg, error=str(exc))

        return healthy_ids, failed_results, receipts

    def _flash_single_disk(
        self,
        disk_id: str,
        images: List[IsoInfo],
        backup_receipt: Optional[BackupReceipt],
        shield_vtoyefi_arm64: bool,
        mode_overrides: Optional[Dict[str, TailWriteMode]],
        progress_cb: Optional[Callable[[TaskProgress], None]],
        log_cb: Optional[Callable[[str], None]],
        cancel_event=None,
        enable_boot_logging: bool = True,
    ) -> TaskResult:
        try:
            disk = self.backend.get_disk_info(disk_id)
            assert_safe_target_disk(disk)
            plan = plan_disk_layout(
                images,
                disk_size_bytes=disk.size_bytes,
                shield_vtoyefi_arm64=shield_vtoyefi_arm64,
                mode_overrides=mode_overrides,
            )
            if not plan.fits_disk:
                raise RuntimeError(
                    f"目标盘容量不足，至少还差 {plan.shortfall_bytes / (1024 ** 3):.2f} GB"
                )

            if cancel_event is not None and cancel_event.is_set():
                return TaskResult(disk_id, TaskStatus.CANCELLED, "已取消", backup_receipt=backup_receipt)

            # 1. Install Ventoy GPT with tail reserve
            self._emit(progress_cb, disk_id, TaskStatus.INSTALLING_VENTOY, 0.16, "正在写入 Ventoy GPT…")
            self._log(log_cb, f"[{disk_id}] 安装 Ventoy GPT (保留空间 {plan.ventoy_reserve_mb} MiB)")
            self.backend.install_ventoy_gpt(
                disk_id,
                reserve_mb=plan.ventoy_reserve_mb,
                bundle=self.ventoy_bundle,
            )

            # 2. Optional ARM64 VTOYEFI shield
            if plan.should_disable_vtoyefi_arm64:
                self._log(log_cb, f"[{disk_id}] 隐藏 VTOYEFI/EFI/BOOT/BOOTAA64.EFI 防抢引导")
                self.backend.toggle_vtoyefi_arm64(disk_id, True)

            # 3. Write tail partitions
            total_tail = max(1, len(plan.tail_partitions))
            boot_entries_by_arch: Dict[CpuArch, List[Tuple[int, str, str, str]]] = {}
            used_fat_labels = set()

            for idx, part_plan in enumerate(plan.tail_partitions):
                if cancel_event is not None and cancel_event.is_set():
                    return TaskResult(disk_id, TaskStatus.CANCELLED, "已取消", backup_receipt=backup_receipt)

                frac = 0.25 + 0.45 * (idx / total_tail)
                part_span = 0.45 / total_tail
                self._emit(
                    progress_cb,
                    disk_id,
                    TaskStatus.WRITING_TAIL,
                    frac,
                    f"正在写入独立分区: {part_plan.name}",
                )
                iso = part_plan.source_image
                if iso is None:
                    continue

                def _ext_prog(
                    d_b: int,
                    t_b: int,
                    _base: float = frac,
                    _span: float = part_span,
                    _name: str = part_plan.name,
                ) -> None:
                    sub = (d_b / t_b) if t_b > 0 else 1.0
                    self._emit(
                        progress_cb,
                        disk_id,
                        TaskStatus.WRITING_TAIL,
                        _base + _span * sub,
                        f"解包 {_name}: {int(sub * 100)}%",
                        d_b,
                        t_b,
                    )

                _created, entry = write_planned_tail_partition(
                    self.backend,
                    disk_id,
                    part_plan,
                    used_fat_labels,
                    start_lba=None,
                    enable_boot_logging=enable_boot_logging,
                    progress_cb=_ext_prog,
                    cancel_event=cancel_event,
                    log_cb=log_cb,
                )
                if entry is not None:
                    boot_entries_by_arch.setdefault(part_plan.arch, []).append(entry)

            # 4. Inject same-arch chainload entries into first ESP of each group
            for arch, entries in boot_entries_by_arch.items():
                if len(entries) < 2:
                    continue
                first_idx = entries[0][0]
                peers = [(name, tok, efi_rel) for (_i, name, tok, efi_rel) in entries[1:]]
                mnt = self.backend.mount_partition(disk_id, first_idx)
                try:
                    inject_same_arch_chainload_entries(mnt, peers)
                finally:
                    self.backend.unmount_partition(disk_id, first_idx, mnt)
                self._log(log_cb, f"[{disk_id}] 已向首个 {arch.display_label} 引导区注入 {len(peers)} 个跳转菜单项")

            # 4.5. Bridge LoongArch64 signed EFI onto VTOYEFI (Part 2) for first-ESP-only Kunlun BIOS
            if CpuArch.LOONGARCH64 in boot_entries_by_arch:
                la_first_idx, _la_name, la_tok, _la_efi_rel = boot_entries_by_arch[CpuArch.LOONGARCH64][0]
                self._install_vtoyefi_loongarch_bridge(disk_id, la_first_idx, la_tok, log_cb)

            # 5. Seed Ventoy log dir & copy Ventoy main-zone ISOs
            if plan.ventoy_images or enable_boot_logging:
                self._emit(progress_cb, disk_id, TaskStatus.COPYING_VENTOY, 0.72, "正在准备 Ventoy 主区…")
                v_mnt = self.backend.mount_partition(disk_id, 1)
                try:
                    if enable_boot_logging:
                        seed_ventoy_log_dir(v_mnt)
                        self._log(log_cb, f"[{disk_id}] 已初始化 LINEBOOT_LOGS 自动日志目录")
                    if plan.ventoy_images:
                        total_v = sum(i.total_size for i in plan.ventoy_images)
                        done_v = 0
                        for iso in plan.ventoy_images:
                            def _cp(d_b: int, _t_b: int) -> None:
                                overall = done_v + d_b
                                frac = 0.72 + 0.23 * (overall / total_v if total_v > 0 else 1.0)
                                self._emit(progress_cb, disk_id, TaskStatus.COPYING_VENTOY, frac, f"拷贝: {iso.filename}", overall, total_v)

                            written = _copy_file_verified(
                                iso.path, v_mnt / iso.filename, progress_cb=_cp, cancel_event=cancel_event
                            )
                            done_v += written
                            self._log(log_cb, f"[{disk_id}] 已拷贝主区镜像: {iso.filename}")
                finally:
                    self.backend.unmount_partition(disk_id, 1, v_mnt)

            # 6. Flush & complete
            self._emit(progress_cb, disk_id, TaskStatus.VERIFYING, 0.96, "正在刷写磁盘缓存…")
            self.backend.flush_disk(disk_id)
            self._emit(progress_cb, disk_id, TaskStatus.DONE, 1.0, "制作完成")
            self._log(log_cb, f"[{disk_id}] 混刷制盘完成")
            return TaskResult(disk_id, TaskStatus.DONE, "制作完成", backup_receipt=backup_receipt)

        except InterruptedError:
            self._emit(progress_cb, disk_id, TaskStatus.CANCELLED, 0.0, "已取消")
            return TaskResult(disk_id, TaskStatus.CANCELLED, "已取消", backup_receipt=backup_receipt)
        except Exception as exc:
            msg = str(exc)
            self._log(log_cb, f"[{disk_id}] 失败: {msg}")
            self._emit(progress_cb, disk_id, TaskStatus.FAILED, 0.0, msg)
            return TaskResult(disk_id, TaskStatus.FAILED, msg, backup_receipt=backup_receipt, error=msg)

    def run(
        self,
        disk_ids: List[str],
        images: List[IsoInfo],
        backup_decision: BackupDecision,
        shield_vtoyefi_arm64: bool = True,
        mode_overrides: Optional[Dict[str, TailWriteMode]] = None,
        progress_cb: Optional[Callable[[TaskProgress], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
        cancel_event=None,
        enable_boot_logging: bool = True,
    ) -> Dict[str, TaskResult]:
        if not disk_ids:
            return {}
        healthy_ids, results, receipts = self._run_backups(
            disk_ids, backup_decision, progress_cb, log_cb, cancel_event=cancel_event
        )
        if not healthy_ids:
            return results

        workers = min(self.max_workers, len(healthy_ids))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(
                    self._flash_single_disk,
                    did,
                    images,
                    receipts.get(did),
                    shield_vtoyefi_arm64,
                    mode_overrides,
                    progress_cb,
                    log_cb,
                    cancel_event,
                    enable_boot_logging,
                ): did
                for did in healthy_ids
            }
            for fut in as_completed(futs):
                did = futs[fut]
                results[did] = fut.result()
        return results
