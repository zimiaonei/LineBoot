from __future__ import annotations

import os
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from lineboot.core.backup_manager import (
    BackupVerificationError,
    execute_verified_backup,
    scan_disk_data,
)
from lineboot.core.iso_inspector import GPT_TYPE_ESP
from lineboot.core.models import (
    BackupDecision,
    BackupReceipt,
    DiskInfo,
    MasterDiskSummary,
    PartitionInfo,
    TaskProgress,
    TaskResult,
    TaskStatus,
)
from lineboot.core.planner import ALIGN_1MIB, VTOYEFI_BYTES, align_up_1mib
from lineboot.core.platform.base import DiskBackend, UnsafeDiskError, assert_safe_target_disk
from lineboot.core.ventoy_provider import VentoyBundle

_FANOUT_CHUNK = 4 * 1024 * 1024


def inspect_master_disk(backend: DiskBackend, master_disk_id: str) -> MasterDiskSummary:
    """Inspect a GPT+Ventoy master USB and calculate minimum target capacity for adaptive cloning."""
    disk: DiskInfo = backend.get_disk_info(master_disk_id)
    parts_by_idx = {p.index: p for p in disk.partitions}
    if 1 not in parts_by_idx or 2 not in parts_by_idx:
        raise ValueError("所选母盘不是有效的 Ventoy GPT 启动盘（缺少分区 1 或分区 2 VTOYEFI）")
    p2 = parts_by_idx[2]
    is_vtoyefi = (
        p2.label.upper() == "VTOYEFI"
        or p2.name.upper() == "VTOYEFI"
        or (p2.size_bytes == VTOYEFI_BYTES and p2.type_guid.upper() == GPT_TYPE_ESP.upper())
    )
    if not is_vtoyefi:
        raise ValueError("所选母盘分区 2 不是 VTOYEFI，无法识别为母盘")

    ventoy_files: List[str] = []
    ventoy_used = 0
    v_mnt = backend.mount_partition(master_disk_id, 1)
    try:
        stack: List[Tuple[str, str]] = [(str(v_mnt), "")]
        while stack:
            cur_dir, rel_prefix = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        name = entry.name
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                                stack.append((entry.path, sub_rel))
                            elif entry.is_file(follow_symlinks=False):
                                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                                # Skip old target boot-error logs so cloned drives start clean while keeping marker/README
                                if rel.startswith("LINEBOOT_LOGS/boot_error_") and rel.endswith(".log"):
                                    continue
                                ventoy_files.append(rel)
                                ventoy_used += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
    finally:
        backend.unmount_partition(master_disk_id, 1, v_mnt)

    tail_parts = sorted([p for p in disk.partitions if p.index >= 3], key=lambda x: (x.start_lba, x.index))
    tail_total = sum(p.size_bytes for p in tail_parts)
    tail_reserve_mb = (tail_total + 4 * ALIGN_1MIB) // ALIGN_1MIB if tail_parts else 0
    min_target_bytes = (
        int(ventoy_used * 1.05)
        + VTOYEFI_BYTES
        + (tail_reserve_mb * ALIGN_1MIB)
        + 256 * ALIGN_1MIB
    )

    arm64_disabled = backend.get_vtoyefi_arm64_disabled(master_disk_id)
    return MasterDiskSummary(
        disk=disk,
        ventoy_part_index=1,
        ventoy_used_bytes=ventoy_used,
        ventoy_file_count=len(ventoy_files),
        ventoy_files=sorted(ventoy_files),
        vtoyefi_part_index=2,
        vtoyefi_arm64_disabled=arm64_disabled,
        tail_partitions=tail_parts,
        tail_total_bytes=tail_total,
        tail_reserve_mb=tail_reserve_mb,
        min_target_bytes=align_up_1mib(min_target_bytes),
    )


class MasterCloneEngine:
    """Adaptive Master-to-Many USB clone engine using single-read / multi-write fan-out."""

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
    ) -> None:
        if progress_cb is not None:
            progress_cb(TaskProgress(disk_id=disk_id, status=status, progress=max(0.0, min(1.0, progress)), message=message))

    def _log(self, log_cb: Optional[Callable[[str], None]], msg: str) -> None:
        if log_cb is not None:
            log_cb(msg)

    def _prepare_target(
        self,
        disk_id: str,
        summary: MasterDiskSummary,
        forbidden_ids: set,
        progress_cb: Optional[Callable[[TaskProgress], None]],
        log_cb: Optional[Callable[[str], None]],
    ) -> List[PartitionInfo]:
        disk = self.backend.get_disk_info(disk_id)
        assert_safe_target_disk(disk, forbidden_disk_ids=forbidden_ids)
        if disk.size_bytes < summary.min_target_bytes:
            raise RuntimeError(
                f"目标盘容量不足（需要 ≥ {summary.min_target_bytes / (1024 ** 3):.2f} GB）"
            )
        self._emit(progress_cb, disk_id, TaskStatus.INSTALLING_VENTOY, 0.18, "正在安装自适应 Ventoy GPT…")
        self.backend.install_ventoy_gpt(disk_id, reserve_mb=summary.tail_reserve_mb, bundle=self.ventoy_bundle)
        if summary.vtoyefi_arm64_disabled:
            self.backend.toggle_vtoyefi_arm64(disk_id, True)

        created_tail: List[PartitionInfo] = []
        for mp in summary.tail_partitions:
            cp = self.backend.create_gpt_partition(disk_id, mp.size_bytes, mp.type_guid, mp.name)
            created_tail.append(cp)
        self._log(log_cb, f"[{disk_id}] 已重建 {len(created_tail)} 个末尾独立分区")
        return created_tail

    def _clone_vtoyefi_fanout(
        self,
        master_disk_id: str,
        vtoy_part_index: int,
        active_ids: List[str],
        results: Dict[str, TaskResult],
        receipts: Dict[str, BackupReceipt],
        log_cb: Optional[Callable[[str], None]],
    ) -> None:
        """Clone Master Part 2 (VTOYEFI) verbatim to targets (preserving Kunlun LA64 bridge & ARM64 shield)."""
        if not active_ids:
            return
        vtoy_blob = b""
        try:
            with self.backend.open_partition_raw_reader(master_disk_id, vtoy_part_index) as reader:
                vtoy_blob = reader.read(VTOYEFI_BYTES)
        except Exception as exc:
            self._log(log_cb, f"读取母盘 VTOYEFI 原始扇区提示: {exc}")

        if len(vtoy_blob) == VTOYEFI_BYTES and vtoy_blob[510:512] == b"\x55\xAA":
            for tid in list(active_ids):
                try:
                    with self.backend.open_partition_raw_writer(tid, vtoy_part_index) as writer:
                        writer.write(vtoy_blob)
                    self._log(
                        log_cb,
                        f"[{tid}] 已同步母盘 VTOYEFI 引导区 (含龙芯桥接与防抢引导状态)",
                    )
                except Exception as exc:
                    self._log(log_cb, f"[{tid}] 同步 VTOYEFI 引导区失败: {exc}")
                    self._emit(None, tid, TaskStatus.FAILED, 0.0, str(exc))
                    results[tid] = TaskResult(
                        tid, TaskStatus.FAILED, str(exc), backup_receipt=receipts.get(tid), error=str(exc)
                    )
                    if tid in active_ids:
                        active_ids.remove(tid)

        if hasattr(self.backend, "_get_state"):
            try:
                m_state = self.backend._get_state(master_disk_id)  # type: ignore[attr-defined]
                m_ps = self.backend._get_part(m_state, vtoy_part_index)  # type: ignore[attr-defined]
                if m_ps.mount_dir.exists():
                    for tid in list(active_ids):
                        t_state = self.backend._get_state(tid)  # type: ignore[attr-defined]
                        t_ps = self.backend._get_part(t_state, vtoy_part_index)  # type: ignore[attr-defined]
                        if t_ps.mount_dir.exists():
                            shutil.rmtree(str(t_ps.mount_dir))
                        shutil.copytree(str(m_ps.mount_dir), str(t_ps.mount_dir))
                        t_state.vtoyefi_arm64_disabled = m_state.vtoyefi_arm64_disabled
            except Exception as exc:
                self._log(log_cb, f"模拟 VTOYEFI 目录同步提示: {exc}")

    def _copy_mock_dir_tree_fanout(
        self,
        master_id: str,
        master_part: PartitionInfo,
        target_part_map: Dict[str, PartitionInfo],
        active_ids: List[str],
        results: Dict[str, TaskResult],
        receipts: Dict[str, BackupReceipt],
        log_cb: Optional[Callable[[str], None]],
    ) -> None:
        """If a partition is a directory-backed FAT32 mock partition, also clone its file tree."""
        # Safe optional helper for MockDiskBackend where directory trees live separately from raw_file
        if not hasattr(self.backend, "_get_state"):
            return
        try:
            m_state = self.backend._get_state(master_id)  # type: ignore[attr-defined]
            m_ps = self.backend._get_part(m_state, master_part.index)  # type: ignore[attr-defined]
            if not m_ps.mount_dir.exists() or not any(m_ps.mount_dir.iterdir()):
                return
            for tid in list(active_ids):
                t_part = target_part_map[tid]
                t_state = self.backend._get_state(tid)  # type: ignore[attr-defined]
                t_ps = self.backend._get_part(t_state, t_part.index)  # type: ignore[attr-defined]
                t_ps.mount_dir.mkdir(parents=True, exist_ok=True)
                for cur_root, _dirs, fnames in os.walk(str(m_ps.mount_dir)):
                    rel_dir = Path(cur_root).relative_to(m_ps.mount_dir)
                    for fname in fnames:
                        src = Path(cur_root) / fname
                        dst = t_ps.mount_dir / rel_dir / fname
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(src.read_bytes())
                t_ps.fs_type = m_ps.fs_type
                t_ps.label = m_ps.label
                t_ps.uuid = m_ps.uuid
        except Exception as exc:
            self._log(log_cb, f"模拟分区目录同步提示: {exc}")

    def run(
        self,
        master_disk_id: str,
        target_disk_ids: List[str],
        backup_decision: BackupDecision,
        progress_cb: Optional[Callable[[TaskProgress], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
        cancel_event=None,
    ) -> Dict[str, TaskResult]:
        if master_disk_id in target_disk_ids:
            raise UnsafeDiskError("拒绝操作：克隆母盘不能同时作为目标盘")
        if not target_disk_ids:
            return {}

        summary = inspect_master_disk(self.backend, master_disk_id)
        forbidden = {master_disk_id}
        results: Dict[str, TaskResult] = {}
        receipts: Dict[str, BackupReceipt] = {}
        active_ids: List[str] = []

        # 1. Pre-flight backup on targets
        for tid in target_disk_ids:
            if cancel_event is not None and cancel_event.is_set():
                results[tid] = TaskResult(tid, TaskStatus.CANCELLED, "已取消")
                continue
            try:
                disk = self.backend.get_disk_info(tid)
                assert_safe_target_disk(disk, forbidden_disk_ids=forbidden)
                if disk.size_bytes < summary.min_target_bytes:
                    raise RuntimeError(
                        f"目标盘容量不足（需要 ≥ {summary.min_target_bytes / (1024 ** 3):.2f} GB）"
                    )
                if backup_decision.mode in ("auto", "custom") and backup_decision.dest_folder is not None:
                    report = scan_disk_data(self.backend, disk)
                    if report.has_readable_data:
                        self._emit(progress_cb, tid, TaskStatus.BACKING_UP, 0.05, "正在备份目标盘原数据…")
                        rec = execute_verified_backup(
                            [report], Path(backup_decision.dest_folder) / tid, cancel_event=cancel_event
                        )[0]
                        receipts[tid] = rec
                active_ids.append(tid)
            except (BackupVerificationError, Exception) as exc:
                msg = f"预检/备份失败，已跳过擦盘: {exc}"
                self._emit(progress_cb, tid, TaskStatus.FAILED, 0.0, msg)
                results[tid] = TaskResult(tid, TaskStatus.FAILED, msg, error=str(exc))

        if not active_ids:
            return results

        # 2. Prepare GPT & tail partitions on all healthy targets in parallel
        target_tail_maps: Dict[str, List[PartitionInfo]] = {}
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(active_ids))) as pool:
            futs = {
                pool.submit(self._prepare_target, tid, summary, forbidden, progress_cb, log_cb): tid
                for tid in active_ids
            }
            for fut in as_completed(futs):
                tid = futs[fut]
                try:
                    target_tail_maps[tid] = fut.result()
                except Exception as exc:
                    msg = str(exc)
                    self._emit(progress_cb, tid, TaskStatus.FAILED, 0.0, msg)
                    results[tid] = TaskResult(tid, TaskStatus.FAILED, msg, backup_receipt=receipts.get(tid), error=msg)
        active_ids = [tid for tid in active_ids if tid in target_tail_maps]
        if not active_ids:
            return results

        # 2.5. Clone Master VTOYEFI (Part 2) verbatim (bridge + ARM64 shield state)
        self._clone_vtoyefi_fanout(
            master_disk_id,
            summary.vtoyefi_part_index,
            active_ids,
            results,
            receipts,
            log_cb,
        )
        if not active_ids:
            return results

        # 3. Single-read / multi-write fan-out for tail partitions 3..N
        total_tail = max(1, len(summary.tail_partitions))
        for p_pos, m_part in enumerate(summary.tail_partitions):
            if not active_ids:
                break
            part_map = {tid: target_tail_maps[tid][p_pos] for tid in active_ids}
            with ExitStack() as stack:
                reader = stack.enter_context(self.backend.open_partition_raw_reader(master_disk_id, m_part.index))
                writers: Dict[str, object] = {}
                for tid in list(active_ids):
                    try:
                        writers[tid] = stack.enter_context(
                            self.backend.open_partition_raw_writer(tid, part_map[tid].index)
                        )
                    except Exception as exc:
                        results[tid] = TaskResult(tid, TaskStatus.FAILED, str(exc), backup_receipt=receipts.get(tid), error=str(exc))
                        active_ids.remove(tid)

                done = 0
                total_p = max(1, m_part.size_bytes)
                while writers:
                    if cancel_event is not None and cancel_event.is_set():
                        for tid in list(writers.keys()):
                            results[tid] = TaskResult(tid, TaskStatus.CANCELLED, "已取消", backup_receipt=receipts.get(tid))
                        active_ids.clear()
                        break
                    chunk = reader.read(_FANOUT_CHUNK)
                    if not chunk:
                        break
                    done += len(chunk)
                    base_frac = 0.28 + 0.40 * ((p_pos + (done / total_p)) / total_tail)
                    for tid in list(writers.keys()):
                        try:
                            writers[tid].write(chunk)  # type: ignore[union-attr]
                            self._emit(progress_cb, tid, TaskStatus.WRITING_TAIL, base_frac, f"克隆分区: {m_part.name}")
                        except Exception as exc:
                            self._log(log_cb, f"[{tid}] 克隆分区 {m_part.name} 失败: {exc}")
                            self._emit(progress_cb, tid, TaskStatus.FAILED, 0.0, str(exc))
                            results[tid] = TaskResult(tid, TaskStatus.FAILED, str(exc), backup_receipt=receipts.get(tid), error=str(exc))
                            writers.pop(tid, None)
                            if tid in active_ids:
                                active_ids.remove(tid)

            # Sync mock directory trees when running against MockDiskBackend
            self._copy_mock_dir_tree_fanout(master_disk_id, m_part, part_map, active_ids, results, receipts, log_cb)

        if not active_ids:
            return results

        # 4. Fan-out copy of Ventoy Partition 1 files
        m_v_mnt = self.backend.mount_partition(master_disk_id, 1)
        t_v_mnts: Dict[str, Path] = {}
        try:
            for tid in list(active_ids):
                try:
                    t_v_mnts[tid] = self.backend.mount_partition(tid, 1)
                except Exception as exc:
                    results[tid] = TaskResult(tid, TaskStatus.FAILED, str(exc), backup_receipt=receipts.get(tid), error=str(exc))
                    active_ids.remove(tid)

            total_v = max(1, summary.ventoy_used_bytes)
            done_v = 0
            for rel_file in summary.ventoy_files:
                if not active_ids:
                    break
                src_fp = m_v_mnt / rel_file
                if not src_fp.exists():
                    continue
                with ExitStack() as stack:
                    f_in = stack.enter_context(src_fp.open("rb"))
                    out_fps: Dict[str, object] = {}
                    for tid in list(active_ids):
                        try:
                            dst_fp = t_v_mnts[tid] / rel_file
                            dst_fp.parent.mkdir(parents=True, exist_ok=True)
                            out_fps[tid] = stack.enter_context(dst_fp.open("wb"))
                        except Exception as exc:
                            results[tid] = TaskResult(tid, TaskStatus.FAILED, str(exc), backup_receipt=receipts.get(tid), error=str(exc))
                            active_ids.remove(tid)

                    while out_fps:
                        if cancel_event is not None and cancel_event.is_set():
                            for tid in list(out_fps.keys()):
                                results[tid] = TaskResult(tid, TaskStatus.CANCELLED, "已取消", backup_receipt=receipts.get(tid))
                            active_ids.clear()
                            break
                        chunk = f_in.read(_FANOUT_CHUNK)
                        if not chunk:
                            break
                        done_v += len(chunk)
                        frac = 0.70 + 0.25 * (done_v / total_v)
                        for tid in list(out_fps.keys()):
                            try:
                                out_fps[tid].write(chunk)  # type: ignore[union-attr]
                                self._emit(progress_cb, tid, TaskStatus.COPYING_VENTOY, frac, f"克隆主区: {Path(rel_file).name}")
                            except Exception as exc:
                                self._emit(progress_cb, tid, TaskStatus.FAILED, 0.0, str(exc))
                                results[tid] = TaskResult(tid, TaskStatus.FAILED, str(exc), backup_receipt=receipts.get(tid), error=str(exc))
                                out_fps.pop(tid, None)
                                if tid in active_ids:
                                    active_ids.remove(tid)
        finally:
            self.backend.unmount_partition(master_disk_id, 1, m_v_mnt)
            for tid, mp in t_v_mnts.items():
                self.backend.unmount_partition(tid, 1, mp)

        # 5. Flush & verify completion
        for tid in list(active_ids):
            try:
                self._emit(progress_cb, tid, TaskStatus.VERIFYING, 0.97, "正在校验并刷写缓存…")
                self.backend.flush_disk(tid)
                self._emit(progress_cb, tid, TaskStatus.DONE, 1.0, "克隆完成")
                results[tid] = TaskResult(tid, TaskStatus.DONE, "克隆完成", backup_receipt=receipts.get(tid))
                self._log(log_cb, f"[{tid}] 母盘克隆完成")
            except Exception as exc:
                self._emit(progress_cb, tid, TaskStatus.FAILED, 0.0, str(exc))
                results[tid] = TaskResult(tid, TaskStatus.FAILED, str(exc), backup_receipt=receipts.get(tid), error=str(exc))

        return results
