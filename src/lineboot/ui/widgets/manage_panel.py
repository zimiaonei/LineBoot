from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from lineboot.core.boot_guide import build_boot_guide_from_managed_disk
from lineboot.core.disk_manager import plan_incremental_addition
from lineboot.core.iso_inspector import UnsupportedImageError, inspect_image
from lineboot.core.models import (
    DiskInfo,
    IsoInfo,
    ManagedDiskInfo,
    TailWriteMode,
    TaskProgress,
    Zone,
)
from lineboot.ui.icons import make_line_icon
from lineboot.ui.qt_compat import (
    ALIGN_CENTER,
    ALIGN_VCENTER,
    CURSOR_POINTING_HAND,
    ELIDE_MIDDLE,
    MSG_NO,
    MSG_YES,
    POLICY_EXPANDING,
    POLICY_FIXED,
    POLICY_MINIMUM,
    QtWidgets,
    Signal,
    exec_dialog,
)
from lineboot.ui.theme import (
    ACCENT_ERROR,
    ACCENT_SUCCESS,
    ACCENT_WARN,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    format_bytes_gb,
)
from lineboot.ui.widgets.boot_guide_dialog import BootGuideCard, BootGuideDialog
from lineboot.ui.widgets.image_list import ImageListWidget
from lineboot.ui.widgets.partition_ruler import PartitionRulerWidget


class ManagePanel(QtWidgets.QWidget):
    """Tab 4 (stack index 3): Lossless NTFS shrink-and-carve incremental USB manager."""

    refreshRequested = Signal()
    diskChanged = Signal(str)
    queueChanged = Signal()
    deleteTailRequested = Signal(str, str, bool)  # (disk_id, item_id, reclaim_if_adjacent)
    deleteVentoyFileRequested = Signal(str, str)  # (disk_id, rel_path)
    reclaimGapRequested = Signal(str)  # disk_id
    addImagesRequested = Signal(list)  # List[Path]

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._disks: List[DiskInfo] = []
        self._info: Optional[ManagedDiskInfo] = None
        self._queue: List[IsoInfo] = []
        self._mode_overrides: Dict[str, TailWriteMode] = {}
        self._busy = False
        self.use_external_image_loader = False
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        # ── Section 01: Pick existing USB ──
        h1 = QtWidgets.QHBoxLayout()
        idx1 = QtWidgets.QLabel("01")
        idx1.setObjectName("SectionIndex")
        t1 = QtWidgets.QLabel("选择已有装机 U 盘")
        t1.setObjectName("SectionTitle")
        s1 = QtWidgets.QLabel("·  不格式化 U 盘，无损压缩 NTFS 主区并增删镜像")
        s1.setObjectName("SectionSub")
        h1.addWidget(idx1)
        h1.addWidget(t1)
        h1.addWidget(s1)
        h1.addStretch(1)
        self.refresh_btn = QtWidgets.QPushButton("刷新")
        self.refresh_btn.setIcon(make_line_icon("refresh", 14))
        self.refresh_btn.setCursor(CURSOR_POINTING_HAND)
        self.refresh_btn.clicked.connect(self.refreshRequested.emit)
        h1.addWidget(self.refresh_btn)
        layout.addLayout(h1)

        picker_card = QtWidgets.QFrame()
        picker_card.setObjectName("Card")
        pl = QtWidgets.QHBoxLayout(picker_card)
        pl.setContentsMargins(14, 10, 14, 10)
        pl.setSpacing(10)
        pl.addWidget(QtWidgets.QLabel("U 盘："))
        self.disk_combo = QtWidgets.QComboBox()
        self.disk_combo.setMinimumWidth(300)
        self.disk_combo.currentIndexChanged.connect(self._on_combo_changed)
        pl.addWidget(self.disk_combo, 1)
        self.fs_pill = QtWidgets.QLabel("未选择")
        self.fs_pill.setObjectName("StatusPillWarn")
        self.fs_pill.setSizePolicy(POLICY_FIXED, POLICY_FIXED)
        pl.addWidget(self.fs_pill)
        layout.addWidget(picker_card)

        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(16)
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)

        self.progress_lbl = QtWidgets.QLabel("")
        self.progress_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px;")
        self.progress_lbl.hide()
        layout.addWidget(self.progress_lbl)

        # ── Section 02: Live GPT partition ruler & reclaim ──
        h2 = QtWidgets.QHBoxLayout()
        idx2 = QtWidgets.QLabel("02")
        idx2.setObjectName("SectionIndex")
        t2 = QtWidgets.QLabel("当前 GPT 分区视图")
        t2.setObjectName("SectionTitle")
        self.ruler_sub = QtWidgets.QLabel("·  选择 U 盘后显示主区、引导区、独立分区与未分配空位")
        self.ruler_sub.setObjectName("SectionSub")
        h2.addWidget(idx2)
        h2.addWidget(t2)
        h2.addWidget(self.ruler_sub)
        h2.addStretch(1)
        self.reclaim_btn = QtWidgets.QPushButton("回收相邻空位至主区")
        self.reclaim_btn.setCursor(CURSOR_POINTING_HAND)
        self.reclaim_btn.clicked.connect(self._on_reclaim_clicked)
        self.reclaim_btn.hide()
        h2.addWidget(self.reclaim_btn)
        self.boot_guide_btn = QtWidgets.QPushButton("弹出引导指引")
        self.boot_guide_btn.setCursor(CURSOR_POINTING_HAND)
        self.boot_guide_btn.clicked.connect(self._open_boot_guide_dialog)
        self.boot_guide_btn.hide()
        h2.addWidget(self.boot_guide_btn)
        layout.addLayout(h2)

        self.ruler = PartitionRulerWidget()
        layout.addWidget(self.ruler)

        self.cap_summary_lbl = QtWidgets.QLabel("")
        self.cap_summary_lbl.setWordWrap(True)
        self.cap_summary_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
        self.cap_summary_lbl.hide()
        layout.addWidget(self.cap_summary_lbl)

        # ── Section 03: Live BIOS partition-number boot guide ──
        self.boot_guide_section = QtWidgets.QWidget()
        bgl = QtWidgets.QVBoxLayout(self.boot_guide_section)
        bgl.setContentsMargins(0, 0, 0, 0)
        bgl.setSpacing(8)
        hg = QtWidgets.QHBoxLayout()
        idxg = QtWidgets.QLabel("03")
        idxg.setObjectName("SectionIndex")
        tg = QtWidgets.QLabel("BIOS 启动项分区号对照")
        tg.setObjectName("SectionTitle")
        sg = QtWidgets.QLabel("·  开机按 F8 / F11 / F12 时按分区号选择（含 Secure Boot / MOK 提示）")
        sg.setObjectName("SectionSub")
        hg.addWidget(idxg)
        hg.addWidget(tg)
        hg.addWidget(sg)
        hg.addStretch(1)
        bgl.addLayout(hg)
        self.boot_guide_card = BootGuideCard(show_copy_btn=True)
        bgl.addWidget(self.boot_guide_card)
        self.boot_guide_section.hide()
        layout.addWidget(self.boot_guide_section)

        # ── Section 04: Existing images (single-item delete) ──
        h3 = QtWidgets.QHBoxLayout()
        idx3 = QtWidgets.QLabel("04")
        idx3.setObjectName("SectionIndex")
        t3 = QtWidgets.QLabel("已有镜像清单")
        t3.setObjectName("SectionTitle")
        s3 = QtWidgets.QLabel("·  支持单项删除（不动其他分区与主区数据）")
        s3.setObjectName("SectionSub")
        h3.addWidget(idx3)
        h3.addWidget(t3)
        h3.addWidget(s3)
        h3.addStretch(1)
        layout.addLayout(h3)

        self.existing_card = QtWidgets.QFrame()
        self.existing_card.setObjectName("Card")
        self.existing_card.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
        self.existing_layout = QtWidgets.QVBoxLayout(self.existing_card)
        self.existing_layout.setContentsMargins(0, 0, 0, 0)
        self.existing_layout.setSpacing(0)
        layout.addWidget(self.existing_card)
        self._rebuild_existing_list()

        # ── Section 05: Incremental add queue ──
        h4 = QtWidgets.QHBoxLayout()
        idx4 = QtWidgets.QLabel("05")
        idx4.setObjectName("SectionIndex")
        t4 = QtWidgets.QLabel("增量追加新镜像")
        t4.setObjectName("SectionTitle")
        s4 = QtWidgets.QLabel("·  拖入或添加新 ISO / IMG，自动复用空位或无损压缩 NTFS 主区")
        s4.setObjectName("SectionSub")
        h4.addWidget(idx4)
        h4.addWidget(t4)
        h4.addWidget(s4)
        h4.addStretch(1)
        self.add_img_btn = QtWidgets.QPushButton("添加镜像")
        self.add_img_btn.setIcon(make_line_icon("plus", 13))
        self.add_img_btn.setCursor(CURSOR_POINTING_HAND)
        self.add_img_btn.clicked.connect(self._pick_images_dialog)
        h4.addWidget(self.add_img_btn)
        layout.addLayout(h4)

        self.image_list = ImageListWidget()
        self.image_list.filesDropped.connect(self._on_files_dropped)
        self.image_list.zoneToggled.connect(self._on_zone_toggled)
        self.image_list.imageRemoved.connect(self._on_image_removed)
        layout.addWidget(self.image_list)

        self.plan_hint_lbl = QtWidgets.QLabel("")
        self.plan_hint_lbl.setWordWrap(True)
        self.plan_hint_lbl.setObjectName("HintLine")
        self.plan_hint_lbl.hide()
        layout.addWidget(self.plan_hint_lbl)
        layout.addStretch(1)

    def set_disks(self, disks: List[DiskInfo]) -> None:
        self._disks = list(disks)
        prev_id = self.current_disk_id()
        self.disk_combo.blockSignals(True)
        self.disk_combo.clear()
        self.disk_combo.addItem("— 请选择已有装机 U 盘 —", "")
        restore_idx = 0
        for i, d in enumerate(self._disks, start=1):
            label = f"{d.model} · {format_bytes_gb(d.size_bytes)} ({d.device_path})"
            self.disk_combo.addItem(label, d.disk_id)
            if d.disk_id == prev_id:
                restore_idx = i
        self.disk_combo.setCurrentIndex(restore_idx)
        self.disk_combo.blockSignals(False)

    def current_disk_id(self) -> str:
        val = self.disk_combo.currentData()
        return str(val or "")

    def _on_combo_changed(self, _idx: int) -> None:
        self.diskChanged.emit(self.current_disk_id())

    def _set_pill(self, text: str, ok: bool) -> None:
        self.fs_pill.setObjectName("StatusPillOk" if ok else "StatusPillWarn")
        self.fs_pill.setText(text)
        self.fs_pill.style().unpolish(self.fs_pill)
        self.fs_pill.style().polish(self.fs_pill)

    def set_loading(self, message: str = "正在读取分区结构与 NTFS 可压缩空间…") -> None:
        self._info = None
        self.ruler.set_managed_disk(None)
        self._set_pill("读取中…", False)
        self.cap_summary_lbl.setText(message)
        self.cap_summary_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px;")
        self.cap_summary_lbl.show()
        self.reclaim_btn.hide()
        self.boot_guide_btn.hide()
        self.boot_guide_section.hide()
        self.boot_guide_card.set_guide(None)
        self._rebuild_existing_list()
        self.queueChanged.emit()

    def set_managed_info(self, info: Optional[ManagedDiskInfo], error: Optional[str] = None) -> None:
        self._info = info
        self.ruler.set_managed_disk(info)
        if error:
            self._set_pill("不可管理", False)
            self.cap_summary_lbl.setText(f"无法读取该 U 盘：{error}")
            self.cap_summary_lbl.setStyleSheet(f"color: {ACCENT_ERROR}; font-size: 12px;")
            self.cap_summary_lbl.show()
            self.reclaim_btn.hide()
            self.boot_guide_btn.hide()
            self.boot_guide_section.hide()
            self.boot_guide_card.set_guide(None)
        elif info is None:
            self._set_pill("未选择", False)
            self.cap_summary_lbl.hide()
            self.reclaim_btn.hide()
            self.boot_guide_btn.hide()
            self.boot_guide_section.hide()
            self.boot_guide_card.set_guide(None)
        else:
            if info.can_shrink_main:
                self._set_pill(f"{info.ventoy_fs} · 可无损缩容", True)
            else:
                self._set_pill(f"{info.ventoy_fs or '未知'} · 仅限复用空位", False)
            parts_txt = [
                f"Ventoy 主区 {info.ventoy_fs or '未知'}：已用 {format_bytes_gb(info.ventoy_used_bytes)} / 总 {format_bytes_gb(info.ventoy_size_bytes)}",
                f"独立分区：{len(info.tail_items)} 项",
            ]
            if info.can_shrink_main:
                parts_txt.append(f"可无损压缩：{format_bytes_gb(info.ventoy_shrinkable_bytes)}")
            if info.total_free_gap_bytes > 0:
                parts_txt.append(f"盘尾空位：{format_bytes_gb(info.total_free_gap_bytes)}")
            if info.vtoyefi_arm64_disabled:
                parts_txt.append("VTOYEFI 已隐藏 BOOTAA64.EFI")
            line = "   ·   ".join(parts_txt)
            if info.warnings:
                line = line + "\n" + "  ·  ".join(info.warnings)
                self.cap_summary_lbl.setStyleSheet(f"color: {ACCENT_WARN}; font-size: 12px;")
            else:
                self.cap_summary_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
            self.cap_summary_lbl.setText(line)
            self.cap_summary_lbl.show()
            if info.can_shrink_main and info.adjacent_gap_bytes >= 1024 * 1024:
                self.reclaim_btn.setText(f"回收相邻空位至主区 ({format_bytes_gb(info.adjacent_gap_bytes)})")
                self.reclaim_btn.setEnabled(not self._busy)
                self.reclaim_btn.show()
            else:
                self.reclaim_btn.hide()
            guide = build_boot_guide_from_managed_disk(info)
            self.boot_guide_card.set_guide(guide)
            self.boot_guide_section.show()
            self.boot_guide_btn.setEnabled(not self._busy)
            self.boot_guide_btn.show()

        self._rebuild_existing_list()
        self._update_plan_hint()
        self.queueChanged.emit()

    def _clear_existing_layout(self) -> None:
        while self.existing_layout.count():
            item = self.existing_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _rebuild_existing_list(self) -> None:
        self._clear_existing_layout()
        if self._info is None or (not self._info.tail_items and not self._info.ventoy_files):
            empty = QtWidgets.QLabel(
                "尚未选择装机 U 盘" if self._info is None else "当前 U 盘上暂无可显示的镜像文件或末尾独立分区"
            )
            empty.setAlignment(ALIGN_CENTER)
            empty.setMinimumHeight(60)
            empty.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px;")
            self.existing_layout.addWidget(empty)
            self.existing_layout.activate()
            self.existing_card.updateGeometry()
            self.updateGeometry()
            return

        for it in self._info.tail_items:
            row = QtWidgets.QFrame()
            row.setObjectName("ImageRow")
            row.setMinimumHeight(38)
            rl = QtWidgets.QHBoxLayout(row)
            rl.setContentsMargins(12, 5, 10, 5)
            rl.setSpacing(10)

            badge = QtWidgets.QLabel("独立分区")
            badge.setObjectName("BadgeTail")
            badge.setFixedWidth(78)
            badge.setAlignment(ALIGN_CENTER)
            rl.addWidget(badge)

            part_tag = "+".join(str(x) for x in it.part_indices)
            name_lbl = QtWidgets.QLabel(f"Part {part_tag} · {it.display_name}")
            name_lbl.setStyleSheet(f"font-weight: 500; color: {TEXT_PRIMARY};")
            name_lbl.setToolTip(f"BIOS 分区号: {it.part_indices}")
            name_lbl.setSizePolicy(POLICY_EXPANDING, POLICY_FIXED)
            rl.addWidget(name_lbl, 1)

            arch_lbl = QtWidgets.QLabel(it.arch.display_label)
            arch_lbl.setObjectName("MonoText")
            arch_lbl.setFixedWidth(92)
            arch_lbl.setAlignment(ALIGN_CENTER)
            rl.addWidget(arch_lbl)

            mode_lbl = QtWidgets.QLabel(it.write_mode.short_badge)
            mode_lbl.setObjectName("BadgeMode")
            mode_lbl.setFixedWidth(64)
            mode_lbl.setAlignment(ALIGN_CENTER)
            rl.addWidget(mode_lbl)

            sz_lbl = QtWidgets.QLabel(format_bytes_gb(it.size_bytes))
            sz_lbl.setObjectName("MonoText")
            sz_lbl.setFixedWidth(70)
            sz_lbl.setAlignment(ALIGN_CENTER | ALIGN_VCENTER)
            rl.addWidget(sz_lbl)

            del_btn = QtWidgets.QPushButton("删除")
            del_btn.setFixedWidth(54)
            del_btn.setCursor(CURSOR_POINTING_HAND)
            del_btn.setEnabled(not self._busy)
            del_btn.clicked.connect(lambda _c=False, item=it: self._confirm_delete_tail(item))
            rl.addWidget(del_btn)
            self.existing_layout.addWidget(row)

        for vf in self._info.ventoy_files:
            row = QtWidgets.QFrame()
            row.setObjectName("ImageRow")
            row.setMinimumHeight(38)
            rl = QtWidgets.QHBoxLayout(row)
            rl.setContentsMargins(12, 5, 10, 5)
            rl.setSpacing(10)

            badge = QtWidgets.QLabel("Ventoy 主区")
            badge.setObjectName("BadgeVentoy")
            badge.setFixedWidth(78)
            badge.setAlignment(ALIGN_CENTER)
            rl.addWidget(badge)

            name_lbl = QtWidgets.QLabel(vf.filename)
            name_lbl.setToolTip(vf.rel_path)
            name_lbl.setSizePolicy(POLICY_EXPANDING, POLICY_FIXED)
            fm = name_lbl.fontMetrics()
            name_lbl.setText(fm.elidedText(vf.rel_path, ELIDE_MIDDLE, 280))
            rl.addWidget(name_lbl, 1)

            spacer = QtWidgets.QLabel("文件")
            spacer.setObjectName("MonoText")
            spacer.setFixedWidth(92)
            spacer.setAlignment(ALIGN_CENTER)
            rl.addWidget(spacer)

            mode_lbl = QtWidgets.QLabel("直拷ISO")
            mode_lbl.setObjectName("BadgeMode")
            mode_lbl.setFixedWidth(64)
            mode_lbl.setAlignment(ALIGN_CENTER)
            rl.addWidget(mode_lbl)

            sz_lbl = QtWidgets.QLabel(format_bytes_gb(vf.size_bytes))
            sz_lbl.setObjectName("MonoText")
            sz_lbl.setFixedWidth(70)
            sz_lbl.setAlignment(ALIGN_CENTER | ALIGN_VCENTER)
            rl.addWidget(sz_lbl)

            del_btn = QtWidgets.QPushButton("删除")
            del_btn.setFixedWidth(54)
            del_btn.setCursor(CURSOR_POINTING_HAND)
            del_btn.setEnabled(not self._busy)
            del_btn.clicked.connect(lambda _c=False, rel=vf.rel_path, fn=vf.filename: self._confirm_delete_ventoy(rel, fn))
            rl.addWidget(del_btn)
            self.existing_layout.addWidget(row)

        self.existing_layout.activate()
        self.existing_card.updateGeometry()
        self.updateGeometry()

    def _confirm_delete_tail(self, item) -> None:
        if self._info is None:
            return
        detail = f"将删除末尾独立分区「{item.display_name}」（分区号 {item.part_indices}，共 {format_bytes_gb(item.size_bytes)}）。\n不会影响 Ventoy 主区及其他分区，是否继续？"
        ans = QtWidgets.QMessageBox.question(self, "确认删除独立分区", detail, MSG_YES | MSG_NO, MSG_NO)
        if ans == MSG_YES:
            self.deleteTailRequested.emit(self._info.disk.disk_id, item.item_id, False)

    def _confirm_delete_ventoy(self, rel_path: str, filename: str) -> None:
        if self._info is None:
            return
        ans = QtWidgets.QMessageBox.question(
            self,
            "确认删除主区镜像",
            f"将从 Ventoy 主区删除文件：\n{filename}\n\n不会影响末尾独立分区，是否继续？",
            MSG_YES | MSG_NO,
            MSG_NO,
        )
        if ans == MSG_YES:
            self.deleteVentoyFileRequested.emit(self._info.disk.disk_id, rel_path)

    def _on_reclaim_clicked(self) -> None:
        if self._info is None:
            return
        self.reclaimGapRequested.emit(self._info.disk.disk_id)

    def _open_boot_guide_dialog(self) -> None:
        guide = self.boot_guide_card.current_guide()
        if guide is None:
            return
        dlg = BootGuideDialog(
            guide,
            title="上机引导指引 · BIOS 分区号对照",
            subtitle=f"{guide.disk_title} · 开机按 F8 / F11 / F12 时按分区号选择",
            icon_name="shield",
            parent=self,
        )
        dlg.setStyleSheet(self.window().styleSheet() if self.window() is not None else self.styleSheet())
        exec_dialog(dlg)

    def _on_files_dropped(self, paths: List[Path]) -> None:
        if self.use_external_image_loader:
            self.addImagesRequested.emit(paths)
        else:
            self.add_image_paths(paths)

    def _pick_images_dialog(self) -> None:
        files, _flt = QtWidgets.QFileDialog.getOpenFileNames(
            self,
            "选择要追加的系统镜像文件",
            "",
            "System Images (*.iso *.img);;All Files (*)",
        )
        if files:
            paths = [Path(f) for f in files]
            if self.use_external_image_loader:
                self.addImagesRequested.emit(paths)
            else:
                self.add_image_paths(paths)

    def append_inspected_images(
        self,
        infos: List[IsoInfo],
        errors: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        existing = {str(i.path.resolve()).lower() for i in self._queue}
        for info in infos:
            key = str(info.path.resolve()).lower()
            if key in existing:
                continue
            self._queue.append(info)
            existing.add(key)
        self.image_list.set_images(self._queue, self._mode_overrides)
        self._update_plan_hint()
        self.queueChanged.emit()
        if errors:
            for fname, msg in errors:
                QtWidgets.QMessageBox.warning(self, "读取镜像失败", f"{fname}\n\n{msg}")

    def add_image_paths(self, paths: List[Path]) -> None:
        existing = {str(i.path.resolve()).lower() for i in self._queue}
        infos: List[IsoInfo] = []
        errors: List[Tuple[str, str]] = []
        for p in paths:
            try:
                key = str(Path(p).resolve()).lower()
                if key in existing:
                    continue
                info = inspect_image(Path(p))
                infos.append(info)
                existing.add(key)
            except UnsupportedImageError as exc:
                errors.append((p.name, str(exc)))
            except Exception as exc:
                errors.append((p.name, str(exc)))
        self.append_inspected_images(infos, errors=errors)

    def _on_zone_toggled(self, iso: IsoInfo) -> None:
        if not iso.allow_zone_switch:
            return
        iso.zone = Zone.VENTOY if iso.zone == Zone.TAIL else Zone.TAIL
        self.image_list.set_images(self._queue, self._mode_overrides)
        self._update_plan_hint()
        self.queueChanged.emit()

    def _on_image_removed(self, iso: IsoInfo) -> None:
        self._queue = [x for x in self._queue if x is not iso]
        self.image_list.set_images(self._queue, self._mode_overrides)
        self._update_plan_hint()
        self.queueChanged.emit()

    def queued_images(self) -> List[IsoInfo]:
        return list(self._queue)

    def mode_overrides(self) -> Dict[str, TailWriteMode]:
        return dict(self._mode_overrides)

    def clear_queue(self) -> None:
        self._queue.clear()
        self._mode_overrides.clear()
        self.image_list.set_images(self._queue, self._mode_overrides)
        self._update_plan_hint()
        self.queueChanged.emit()

    def _update_plan_hint(self) -> None:
        ok, msg = self.can_apply_queue()
        if not self._queue or self._info is None:
            self.plan_hint_lbl.hide()
            return
        self.plan_hint_lbl.setText(msg)
        self.plan_hint_lbl.setStyleSheet(
            f"color: {ACCENT_SUCCESS if ok else ACCENT_ERROR}; font-size: 12px;"
        )
        self.plan_hint_lbl.show()

    def can_apply_queue(self) -> Tuple[bool, str]:
        if self._info is None:
            return False, "请先选择一张有效的 LineBoot 装机 U 盘"
        if not self._queue:
            return False, "拖入或添加至少一个新镜像后再增量写入"
        notes: List[str] = []
        total_shrink = 0
        for iso in self._queue:
            forced = self._mode_overrides.get(str(iso.path)) or self._mode_overrides.get(iso.filename)
            plan = plan_incremental_addition(self._info, iso, forced_mode=forced)
            if plan.strategy == "insufficient":
                return False, f"{iso.filename}：{plan.reason}"
            total_shrink += plan.shrink_bytes
            notes.append(f"{iso.filename} → {plan.reason}")
        if total_shrink > self._info.ventoy_shrinkable_bytes:
            return (
                False,
                f"本批镜像合计需压缩 {format_bytes_gb(total_shrink)}，超过 NTFS 当前可无损压缩上限 {format_bytes_gb(self._info.ventoy_shrinkable_bytes)}",
            )
        return True, "  ·  ".join(notes)

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.disk_combo.setEnabled(not busy)
        self.refresh_btn.setEnabled(not busy)
        self.add_img_btn.setEnabled(not busy)
        self.reclaim_btn.setEnabled(not busy)
        self.boot_guide_btn.setEnabled(not busy)
        if not busy:
            self.progress_bar.hide()
            self.progress_lbl.hide()
        self._rebuild_existing_list()

    def update_progress(self, tp: TaskProgress) -> None:
        self.progress_bar.show()
        self.progress_lbl.show()
        self.progress_bar.setValue(int(max(0.0, min(1.0, tp.progress)) * 100))
        self.progress_lbl.setText(tp.message)
