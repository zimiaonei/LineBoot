from __future__ import annotations

from typing import Dict, List, Optional, Set

from lineboot.core.models import DiskInfo, DiskScanReport, TaskProgress, TaskStatus
from lineboot.ui.icons import make_line_icon
from lineboot.ui.qt_compat import (
    ALIGN_CENTER,
    CHECK_CHECKED,
    CHECK_UNCHECKED,
    CURSOR_POINTING_HAND,
    POLICY_EXPANDING,
    POLICY_MINIMUM,
    QtWidgets,
    Signal,
)
from lineboot.ui.theme import (
    ACCENT_ERROR,
    ACCENT_SUCCESS,
    ACCENT_WARN,
    TEXT_MUTED,
    TEXT_SECONDARY,
    format_bytes_gb,
)


class _DiskCard(QtWidgets.QFrame):
    toggled = Signal(str, bool)

    def __init__(
        self,
        disk: DiskInfo,
        report: Optional[DiskScanReport],
        selected: bool,
        min_required_bytes: int,
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.disk_id = disk.disk_id
        self._insufficient = min_required_bytes > 0 and disk.size_bytes < min_required_bytes
        self._locked_disabled = self._insufficient
        self._selected = selected and not self._insufficient

        self.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
        self.setMinimumHeight(88)
        self._apply_frame_style()

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        top = QtWidgets.QHBoxLayout()
        top.setSpacing(8)
        self.checkbox = QtWidgets.QCheckBox()
        self.checkbox.setChecked(self._selected)
        self.checkbox.setEnabled(not self._locked_disabled)
        self.checkbox.setCursor(CURSOR_POINTING_HAND)
        self.checkbox.stateChanged.connect(self._on_check_changed)
        top.addWidget(self.checkbox)

        icon_lbl = QtWidgets.QLabel()
        icon_lbl.setPixmap(make_line_icon("usb", 16, ACCENT_ERROR if self._insufficient else "#111111").pixmap(16, 16))
        top.addWidget(icon_lbl)

        title = QtWidgets.QLabel(f"{disk.model} · {format_bytes_gb(disk.size_bytes)}")
        title.setStyleSheet("font-weight: 600; font-size: 13px;")
        title.setMinimumWidth(80)
        top.addWidget(title, 1)
        layout.addLayout(top)

        meta_parts = [disk.device_path.replace("\\\\.\\", "")]
        mps = []
        for p in disk.partitions:
            if p.mountpoint:
                mp = p.mountpoint
                if len(mp) > 20:
                    mp = p.label or p.name or "已挂载"
                mps.append(mp)
        if mps:
            meta_parts.append(",".join(mps))
        meta_txt = " · ".join(meta_parts)

        data_lbl = QtWidgets.QLabel()
        data_lbl.setWordWrap(True)
        if self._insufficient:
            gap = min_required_bytes - disk.size_bytes
            data_lbl.setText(f"{meta_txt} · 容量不足，还差 {format_bytes_gb(gap)}")
            data_lbl.setStyleSheet(f"color: {ACCENT_ERROR}; font-size: 11px;")
        elif report is None:
            data_lbl.setText(f"{meta_txt} · 待扫描")
            data_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
        elif report.has_unreadable_nonempty:
            data_lbl.setText(f"{meta_txt} · ⚠ 含不可直接读取分区")
            data_lbl.setStyleSheet(f"color: {ACCENT_WARN}; font-size: 11px; font-weight: 500;")
        elif report.has_readable_data:
            data_lbl.setText(f"{meta_txt} · ⚠ 含 {format_bytes_gb(report.total_bytes)} ({report.total_files} 个文件)")
            data_lbl.setStyleSheet(f"color: {ACCENT_WARN}; font-size: 11px; font-weight: 500;")
        else:
            data_lbl.setText(f"{meta_txt} · ○ 空盘")
            data_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px;")
        layout.addWidget(data_lbl)

        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)

        self.status_lbl = QtWidgets.QLabel("")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
        self.status_lbl.hide()
        layout.addWidget(self.status_lbl)

    def _apply_frame_style(self) -> None:
        if self._insufficient:
            self.setObjectName("CardError")
        elif self._selected:
            self.setObjectName("CardActive")
        else:
            self.setObjectName("Card")
        self.style().unpolish(self)
        self.style().polish(self)

    def _on_check_changed(self, state: int) -> None:
        checked = (state == CHECK_CHECKED) or (state == 2)
        self._selected = checked
        self._apply_frame_style()
        self.toggled.emit(self.disk_id, checked)

    def set_progress(self, tp: TaskProgress) -> None:
        self.progress.setValue(int(max(0.0, min(1.0, tp.progress)) * 1000))
        self.status_lbl.show()
        self.status_lbl.setText(f"{tp.status.display_label} · {tp.message}")
        if tp.status == TaskStatus.DONE:
            self.progress.setObjectName("DoneBar")
            self.status_lbl.setStyleSheet(f"color: {ACCENT_SUCCESS}; font-size: 11px; font-weight: 600;")
        elif tp.status == TaskStatus.FAILED:
            self.progress.setObjectName("ErrorBar")
            self.status_lbl.setStyleSheet(f"color: {ACCENT_ERROR}; font-size: 11px; font-weight: 600;")
        else:
            self.progress.setObjectName("")
            self.status_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px;")
        self.progress.style().unpolish(self.progress)
        self.progress.style().polish(self.progress)


class DiskGridWidget(QtWidgets.QWidget):
    """2-column minimalist USB card grid with multi-select and per-disk progress."""

    selectionChanged = Signal(list)  # List[str]

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
        self._grid = QtWidgets.QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(10)
        self._grid.setVerticalSpacing(10)
        self._grid.setColumnStretch(0, 1)
        self._grid.setColumnStretch(1, 1)
        self._cards: Dict[str, _DiskCard] = {}
        self._selected_ids: Set[str] = set()
        self._busy = False

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        for card in self._cards.values():
            card.checkbox.setEnabled((not busy) and (not card._locked_disabled))

    def set_disks(
        self,
        disks: List[DiskInfo],
        reports: Dict[str, DiskScanReport],
        min_required_bytes: int = 0,
        preserve_selection: bool = True,
    ) -> None:
        if not preserve_selection:
            self._selected_ids.clear()
        valid_ids = {d.disk_id for d in disks}
        self._selected_ids &= valid_ids

        while self._grid.count():
            item = self._grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._cards.clear()

        if not disks:
            empty = QtWidgets.QFrame()
            empty.setObjectName("Card")
            empty.setMinimumHeight(76)
            el = QtWidgets.QVBoxLayout(empty)
            lbl = QtWidgets.QLabel("未检测到可移动 U 盘 · 插入普通 U 盘后点击右上角「刷新」")
            lbl.setAlignment(ALIGN_CENTER)
            lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px;")
            el.addWidget(lbl)
            self._grid.addWidget(empty, 0, 0, 1, 2)
            self._grid.activate()
            self.updateGeometry()
            self.selectionChanged.emit([])
            return

        for idx, disk in enumerate(disks):
            is_sel = disk.disk_id in self._selected_ids
            if min_required_bytes > 0 and disk.size_bytes < min_required_bytes:
                is_sel = False
                self._selected_ids.discard(disk.disk_id)
            card = _DiskCard(disk, reports.get(disk.disk_id), is_sel, min_required_bytes)
            card.checkbox.setEnabled((not self._busy) and (not card._locked_disabled))
            card.toggled.connect(self._on_card_toggled)
            self._cards[disk.disk_id] = card
            self._grid.addWidget(card, idx // 2, idx % 2)

        self._grid.activate()
        self.updateGeometry()
        self.selectionChanged.emit(self.selected_disk_ids())

    def _on_card_toggled(self, disk_id: str, checked: bool) -> None:
        if checked:
            self._selected_ids.add(disk_id)
        else:
            self._selected_ids.discard(disk_id)
        self.selectionChanged.emit(self.selected_disk_ids())

    def selected_disk_ids(self) -> List[str]:
        return [did for did in self._cards.keys() if did in self._selected_ids]

    def update_progress(self, tp: TaskProgress) -> None:
        card = self._cards.get(tp.disk_id)
        if card is not None:
            card.set_progress(tp)
