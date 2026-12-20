from __future__ import annotations

from typing import Dict, List, Optional

from lineboot.core.models import DiskInfo, DiskScanReport, MasterDiskSummary, TaskProgress
from lineboot.ui.icons import make_line_icon
from lineboot.ui.qt_compat import (
    CURSOR_POINTING_HAND,
    QtWidgets,
    Signal,
)
from lineboot.ui.theme import (
    ACCENT_SUCCESS,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    format_bytes_gb,
)
from lineboot.ui.widgets.disk_grid import DiskGridWidget


class ClonePanel(QtWidgets.QWidget):
    """Tab 2: Adaptive master-to-many USB cloning panel."""

    masterChanged = Signal(str)
    refreshRequested = Signal()
    selectionChanged = Signal(list)

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._disks: List[DiskInfo] = []
        self._reports: Dict[str, DiskScanReport] = {}
        self._summary: Optional[MasterDiskSummary] = None
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        # Section 01: Master picker
        h1 = QtWidgets.QHBoxLayout()
        idx1 = QtWidgets.QLabel("01")
        idx1.setObjectName("SectionIndex")
        t1 = QtWidgets.QLabel("选择已测通的母盘")
        t1.setObjectName("SectionTitle")
        s1 = QtWidgets.QLabel("·  末尾独立分区原样扇出克隆，Ventoy 主区自适应目标盘容量")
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

        master_card = QtWidgets.QFrame()
        master_card.setObjectName("Card")
        mcl = QtWidgets.QVBoxLayout(master_card)
        mcl.setContentsMargins(14, 12, 14, 12)
        mcl.setSpacing(8)

        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel("母盘："))
        self.master_combo = QtWidgets.QComboBox()
        self.master_combo.setMinimumWidth(300)
        self.master_combo.currentIndexChanged.connect(self._on_master_index_changed)
        row.addWidget(self.master_combo, 1)
        mcl.addLayout(row)

        self.summary_lbl = QtWidgets.QLabel("请选择一张已制作完成的 Ventoy GPT 母盘以读取分区结构")
        self.summary_lbl.setWordWrap(True)
        self.summary_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px;")
        mcl.addWidget(self.summary_lbl)
        layout.addWidget(master_card)

        # Section 02: Target USBs
        h2 = QtWidgets.QHBoxLayout()
        idx2 = QtWidgets.QLabel("02")
        idx2.setObjectName("SectionIndex")
        t2 = QtWidgets.QLabel("勾选目标 U 盘")
        t2.setObjectName("SectionTitle")
        self.target_hint = QtWidgets.QLabel("·  自动排除母盘与容量不足盘")
        self.target_hint.setObjectName("SectionSub")
        h2.addWidget(idx2)
        h2.addWidget(t2)
        h2.addWidget(self.target_hint)
        h2.addStretch(1)
        layout.addLayout(h2)

        self.target_grid = DiskGridWidget()
        self.target_grid.selectionChanged.connect(self.selectionChanged.emit)
        layout.addWidget(self.target_grid)
        layout.addStretch(1)

    def set_disks(self, disks: List[DiskInfo], reports: Dict[str, DiskScanReport]) -> None:
        self._disks = list(disks)
        self._reports = dict(reports)
        prev_id = self.current_master_id()
        self.master_combo.blockSignals(True)
        self.master_combo.clear()
        self.master_combo.addItem("— 请选择母盘 —", "")
        restore_idx = 0
        for i, d in enumerate(self._disks, start=1):
            label = f"{d.model} · {format_bytes_gb(d.size_bytes)} ({d.device_path})"
            self.master_combo.addItem(label, d.disk_id)
            if d.disk_id == prev_id:
                restore_idx = i
        self.master_combo.setCurrentIndex(restore_idx)
        self.master_combo.blockSignals(False)
        self._refresh_target_grid()

    def current_master_id(self) -> str:
        val = self.master_combo.currentData()
        return str(val or "")

    def set_master_loading(self, message: str = "正在读取母盘分区结构与主区文件清单…") -> None:
        self._summary = None
        self.summary_lbl.setText(message)
        self.summary_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px;")

    def set_master_summary(self, summary: Optional[MasterDiskSummary], error: str = "") -> None:
        self._summary = summary
        if error:
            self.summary_lbl.setText(f"无法作为母盘：{error}")
            self.summary_lbl.setStyleSheet("color: #B91C1C; font-size: 12px;")
        elif summary is None:
            self.summary_lbl.setText("请选择一张已制作完成的 Ventoy GPT 母盘以读取分区结构")
            self.summary_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px;")
        else:
            lines = [
                f"Ventoy 主区已用：{format_bytes_gb(summary.ventoy_used_bytes)}（{summary.ventoy_file_count} 个文件）"
                f"   |   末尾独立分区：{len(summary.tail_partitions)} 个（共 {format_bytes_gb(summary.tail_total_bytes)}）"
            ]
            for tp in summary.tail_partitions:
                lines.append(f"  ├─ Part {tp.index}: {tp.name or '未命名'}  ({format_bytes_gb(tp.size_bytes)} · {tp.fs_type or 'RAW'})")
            if summary.vtoyefi_arm64_disabled:
                lines.append("  └─ VTOYEFI 防冲突：已隐藏 BOOTAA64.EFI（克隆时自动同步）")
            lines.append(
                f"目标盘最低容量要求：≥ {format_bytes_gb(summary.min_target_bytes)}（主区自动适配目标盘剩余空间）"
            )
            self.summary_lbl.setText("\n".join(lines))
            self.summary_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 12px;")
            self.target_hint.setText(f"·  需 ≥ {format_bytes_gb(summary.min_target_bytes)}，自动排除母盘")
        self._refresh_target_grid()

    def _on_master_index_changed(self, _idx: int) -> None:
        mid = self.current_master_id()
        self.masterChanged.emit(mid)
        self._refresh_target_grid()

    def _refresh_target_grid(self) -> None:
        mid = self.current_master_id()
        targets = [d for d in self._disks if d.disk_id != mid]
        min_req = self._summary.min_target_bytes if self._summary is not None else 0
        self.target_grid.set_disks(targets, self._reports, min_required_bytes=min_req)

    def selected_target_ids(self) -> List[str]:
        return self.target_grid.selected_disk_ids()

    def set_busy(self, busy: bool) -> None:
        self.master_combo.setEnabled(not busy)
        self.refresh_btn.setEnabled(not busy)
        self.target_grid.set_busy(busy)

    def update_progress(self, tp: TaskProgress) -> None:
        self.target_grid.update_progress(tp)
