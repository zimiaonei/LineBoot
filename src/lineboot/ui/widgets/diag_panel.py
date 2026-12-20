from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from lineboot.core.boot_diag import (
    clear_usb_boot_logs,
    collect_usb_diagnostics,
    format_diag_report_text,
)
from lineboot.core.models import DiskInfo, UsbDiagReport
from lineboot.core.platform.base import DiskBackend
from lineboot.ui.icons import make_line_icon
from lineboot.ui.qt_compat import CURSOR_POINTING_HAND, POLICY_EXPANDING, POLICY_MINIMUM, QtWidgets, Signal
from lineboot.ui.theme import (
    ACCENT_ERROR,
    ACCENT_SUCCESS,
    ACCENT_WARN,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    format_bytes_gb,
)


class DiagPanel(QtWidgets.QWidget):
    """Tab 3: Read, interpret, export, and clear automatic USB boot-failure logs."""

    refreshRequested = Signal()
    statusMessage = Signal(str)
    readRequested = Signal(str)
    clearRequested = Signal(str)

    def __init__(self, backend: DiskBackend, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.backend = backend
        self._disks: List[DiskInfo] = []
        self._report: Optional[UsbDiagReport] = None
        self.use_external_runner = False
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        # Section 01: Disk picker
        h1 = QtWidgets.QHBoxLayout()
        idx1 = QtWidgets.QLabel("01")
        idx1.setObjectName("SectionIndex")
        t1 = QtWidgets.QLabel("选择待诊断 U 盘")
        t1.setObjectName("SectionTitle")
        s1 = QtWidgets.QLabel("·  自动读取 Ventoy 主区与末尾隐藏 ESP 分区内的引导报错日志")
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
        pl.addWidget(self.disk_combo, 1)
        self.scan_btn = QtWidgets.QPushButton("读取引导日志")
        self.scan_btn.setCursor(CURSOR_POINTING_HAND)
        self.scan_btn.clicked.connect(self._on_scan_clicked)
        pl.addWidget(self.scan_btn)
        layout.addWidget(picker_card)

        # Section 02: Smart Diagnosis Cards
        h2 = QtWidgets.QHBoxLayout()
        idx2 = QtWidgets.QLabel("02")
        idx2.setObjectName("SectionIndex")
        t2 = QtWidgets.QLabel("智能诊断结论")
        t2.setObjectName("SectionTitle")
        h2.addWidget(idx2)
        h2.addWidget(t2)
        h2.addStretch(1)
        layout.addLayout(h2)

        self.summary_card = QtWidgets.QFrame()
        self.summary_card.setObjectName("Card")
        self.summary_card.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
        scl = QtWidgets.QVBoxLayout(self.summary_card)
        scl.setContentsMargins(14, 12, 14, 12)
        scl.setSpacing(6)
        self.summary_title = QtWidgets.QLabel("插入刚尝试装机失败的 U 盘，点击「读取引导日志」查看原因")
        self.summary_title.setWordWrap(True)
        self.summary_title.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 13px; font-weight: 600;")
        scl.addWidget(self.summary_title)
        self.summary_advice = QtWidgets.QLabel("")
        self.summary_advice.setWordWrap(True)
        self.summary_advice.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
        self.summary_advice.hide()
        scl.addWidget(self.summary_advice)
        layout.addWidget(self.summary_card)

        self.parts_container = QtWidgets.QWidget()
        self.parts_container.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
        self.parts_layout = QtWidgets.QVBoxLayout(self.parts_container)
        self.parts_layout.setContentsMargins(0, 0, 0, 0)
        self.parts_layout.setSpacing(8)
        layout.addWidget(self.parts_container)

        # Section 03: Raw log viewer + actions
        h3 = QtWidgets.QHBoxLayout()
        idx3 = QtWidgets.QLabel("03")
        idx3.setObjectName("SectionIndex")
        t3 = QtWidgets.QLabel("原始日志与导出")
        t3.setObjectName("SectionTitle")
        h3.addWidget(idx3)
        h3.addWidget(t3)
        h3.addStretch(1)
        self.export_btn = QtWidgets.QPushButton("导出报告 (.txt)")
        self.export_btn.setCursor(CURSOR_POINTING_HAND)
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._export_report)
        h3.addWidget(self.export_btn)
        self.clear_btn = QtWidgets.QPushButton("清空旧日志")
        self.clear_btn.setCursor(CURSOR_POINTING_HAND)
        self.clear_btn.setEnabled(False)
        self.clear_btn.clicked.connect(self._on_clear_clicked)
        h3.addWidget(self.clear_btn)
        layout.addLayout(h3)

        raw_card = QtWidgets.QFrame()
        raw_card.setObjectName("Card")
        rcl = QtWidgets.QVBoxLayout(raw_card)
        rcl.setContentsMargins(0, 0, 0, 0)
        self.raw_view = QtWidgets.QPlainTextEdit()
        self.raw_view.setObjectName("LogConsole")
        self.raw_view.setReadOnly(True)
        self.raw_view.setMinimumHeight(140)
        self.raw_view.setPlaceholderText("此处显示读取到的 lineboot.env 状态变量与内核/Initramfs 原始报错日志…")
        rcl.addWidget(self.raw_view)
        layout.addWidget(raw_card)
        layout.addStretch(1)

    def set_backend(self, backend: DiskBackend) -> None:
        self.backend = backend

    def set_disks(self, disks: List[DiskInfo]) -> None:
        self._disks = list(disks)
        prev = self.current_disk_id()
        self.disk_combo.blockSignals(True)
        self.disk_combo.clear()
        self.disk_combo.addItem("— 请选择 U 盘 —", "")
        restore = 0
        for i, d in enumerate(self._disks, start=1):
            self.disk_combo.addItem(f"{d.model} · {format_bytes_gb(d.size_bytes)} ({d.device_path})", d.disk_id)
            if d.disk_id == prev:
                restore = i
        self.disk_combo.setCurrentIndex(restore)
        self.disk_combo.blockSignals(False)
        self.scan_btn.setEnabled(bool(self._disks))

    def current_disk_id(self) -> str:
        return str(self.disk_combo.currentData() or "")

    def _on_scan_clicked(self) -> None:
        did = self.current_disk_id()
        if not did:
            self.summary_title.setText("请先在上方下拉框选择一块 U 盘")
            self.summary_title.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 13px; font-weight: 600;")
            self.summary_advice.hide()
            return
        if self.use_external_runner:
            self.readRequested.emit(did)
        else:
            self.read_current_disk()

    def _on_clear_clicked(self) -> None:
        did = self.current_disk_id()
        if not did:
            return
        if self.use_external_runner:
            self.clearRequested.emit(did)
        else:
            self._clear_logs()

    def set_loading(self, message: str = "正在后台扫描 Ventoy 主区与末尾隐藏 ESP 分区日志…") -> None:
        self.scan_btn.setEnabled(False)
        self.clear_btn.setEnabled(False)
        self.summary_card.setObjectName("Card")
        self.summary_card.style().unpolish(self.summary_card)
        self.summary_card.style().polish(self.summary_card)
        self.summary_title.setText(message)
        self.summary_title.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 13px; font-weight: 600;")
        self.summary_advice.hide()

    def show_error(self, message: str) -> None:
        self.scan_btn.setEnabled(bool(self._disks))
        self.summary_card.setObjectName("CardError")
        self.summary_card.style().unpolish(self.summary_card)
        self.summary_card.style().polish(self.summary_card)
        self.summary_title.setText(f"读取失败：{message}")
        self.summary_title.setStyleSheet(f"color: {ACCENT_ERROR}; font-size: 13px; font-weight: 600;")
        self.summary_advice.hide()

    def read_current_disk(self) -> Optional[UsbDiagReport]:
        did = self.current_disk_id()
        if not did:
            self.summary_title.setText("请先在上方下拉框选择一块 U 盘")
            self.summary_title.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 13px; font-weight: 600;")
            self.summary_advice.hide()
            return None
        try:
            report = collect_usb_diagnostics(self.backend, did)
        except Exception as exc:
            self.show_error(str(exc))
            return None
        self.render_report(report)
        self.statusMessage.emit(f"已完成日志诊断：{report.disk.model}")
        return report

    def render_report(self, report: UsbDiagReport) -> None:
        self._report = report
        self.scan_btn.setEnabled(bool(self._disks))
        if report.summary_severity == "error":
            card_name, title_color = "CardError", ACCENT_ERROR
        elif report.summary_severity == "warn":
            card_name, title_color = "CardWarn", ACCENT_WARN
        elif report.summary_severity == "ok":
            card_name, title_color = "Card", ACCENT_SUCCESS
        else:
            card_name, title_color = "Card", TEXT_PRIMARY

        self.summary_card.setObjectName(card_name)
        self.summary_card.style().unpolish(self.summary_card)
        self.summary_card.style().polish(self.summary_card)
        self.summary_title.setText(report.summary_title)
        self.summary_title.setStyleSheet(f"color: {title_color}; font-size: 13px; font-weight: 700;")
        if report.summary_advice:
            self.summary_advice.setText("\n".join(f"• {a}" for a in report.summary_advice))
            self.summary_advice.show()
        else:
            self.summary_advice.hide()

        # Rebuild per-partition cards
        while self.parts_layout.count():
            item = self.parts_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        for rec in report.partition_records:
            pc = QtWidgets.QFrame()
            pc.setObjectName(
                "CardError" if rec.severity == "error" else ("CardWarn" if rec.severity == "warn" else "Card")
            )
            pc.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
            pcl = QtWidgets.QVBoxLayout(pc)
            pcl.setContentsMargins(12, 10, 12, 10)
            pcl.setSpacing(4)
            head = QtWidgets.QLabel(f"Part {rec.part_index} · {rec.part_name}  —  {rec.title}")
            head.setStyleSheet("font-weight: 600; font-size: 12px;")
            pcl.addWidget(head)
            if rec.env_vars:
                meta = "  |  ".join(f"{k}={v}" for k, v in rec.env_vars.items())
                ml = QtWidgets.QLabel(meta)
                ml.setObjectName("MonoText")
                pcl.addWidget(ml)
            if rec.advice:
                for adv in rec.advice:
                    al = QtWidgets.QLabel(f"· {adv}")
                    al.setWordWrap(True)
                    al.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px;")
                    pcl.addWidget(al)
            self.parts_layout.addWidget(pc)
        self.parts_layout.activate()
        self.parts_container.adjustSize()
        self.parts_container.updateGeometry()

        self.raw_view.setPlainText(format_diag_report_text(report))
        self.export_btn.setEnabled(True)
        has_clearable = bool(report.ventoy_logs or report.partition_records)
        self.clear_btn.setEnabled(has_clearable)

    def _export_report(self) -> None:
        if self._report is None:
            return
        path, _flt = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "导出引导故障诊断报告",
            f"lineboot_diag_{self._report.disk.disk_id}.txt",
            "Text Files (*.txt)",
        )
        if not path:
            return
        Path(path).write_text(format_diag_report_text(self._report), encoding="utf-8")
        self.statusMessage.emit(f"已导出诊断报告：{path}")

    def _clear_logs(self) -> None:
        did = self.current_disk_id()
        if not did:
            return
        count = clear_usb_boot_logs(self.backend, did)
        self.statusMessage.emit(f"已清理并重置 {count} 项日志/状态记录")
        self.read_current_disk()
