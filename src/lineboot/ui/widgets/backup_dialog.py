from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from lineboot.core.backup_manager import (
    build_backup_folder_name,
    choose_auto_backup_root,
    validate_custom_backup_target,
)
from lineboot.core.models import (
    BackupDecision,
    DiskScanReport,
    LocalVolumeInfo,
)
from lineboot.ui.icons import make_line_icon
from lineboot.ui.qt_compat import (
    CURSOR_POINTING_HAND,
    QtWidgets,
)
from lineboot.ui.theme import (
    ACCENT_ERROR,
    ACCENT_SUCCESS,
    ACCENT_WARN,
    TEXT_MUTED,
    TEXT_SECONDARY,
    format_bytes_gb,
)


class BackupDialog(QtWidgets.QDialog):
    """Pre-wipe data detection & 3-option backup confirmation modal."""

    def __init__(
        self,
        reports: List[DiskScanReport],
        local_volumes: List[LocalVolumeInfo],
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("写盘前数据保护 · 检测到原有数据")
        self.setMinimumWidth(560)
        self._reports = [r for r in reports if r.needs_confirmation]
        self._target_disks = [r.disk for r in reports]
        self._total_bytes = sum(r.total_bytes for r in self._reports)
        self._has_readable = any(r.has_readable_data for r in self._reports)
        self._has_unreadable = any(r.has_unreadable_nonempty for r in self._reports)
        self._folder_name = build_backup_folder_name()
        excluded_ids = {d.disk_id for d in self._target_disks}
        self._auto_vol = (
            choose_auto_backup_root(local_volumes, self._total_bytes, excluded_ids)
            if self._has_readable
            else None
        )
        self._decision = BackupDecision(mode="none")
        self._build_ui()
        self._update_state()

    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        hdr = QtWidgets.QHBoxLayout()
        ico = QtWidgets.QLabel()
        ico.setPixmap(make_line_icon("warning", 20, ACCENT_WARN).pixmap(20, 20))
        hdr.addWidget(ico)
        title = QtWidgets.QLabel("以下目标 U 盘包含原有数据，擦盘前请确认处理方式")
        title.setStyleSheet("font-size: 14px; font-weight: 700;")
        hdr.addWidget(title, 1)
        root.addLayout(hdr)

        # Summary card
        summary_card = QtWidgets.QFrame()
        summary_card.setObjectName("CardWarn")
        sl = QtWidgets.QVBoxLayout(summary_card)
        sl.setContentsMargins(12, 10, 12, 10)
        sl.setSpacing(4)
        for rep in self._reports:
            parts_desc = []
            if rep.has_readable_data:
                parts_desc.append(f"可读数据 {format_bytes_gb(rep.total_bytes)}（{rep.total_files} 个文件）")
            if rep.has_unreadable_nonempty:
                unr = [p.detected_fs for p in rep.partition_results if p.note]
                parts_desc.append(f"不可直接读取分区 ({', '.join(unr) or '未知'})")
            line = QtWidgets.QLabel(f"• {rep.disk.model} ({rep.disk.device_path}) — {'；'.join(parts_desc)}")
            line.setStyleSheet("font-size: 12px;")
            sl.addWidget(line)
        root.addWidget(summary_card)

        if self._has_unreadable:
            unr_warn = QtWidgets.QLabel(
                "注意：不可直接读取分区（如 ext4 / BitLocker / LUKS / ISO9660）无法由当前系统自动备份，继续写盘将被彻底清除。"
            )
            unr_warn.setWordWrap(True)
            unr_warn.setStyleSheet(f"color: {ACCENT_ERROR}; font-size: 12px; font-weight: 600;")
            root.addWidget(unr_warn)

        # Option A: Auto backup
        self.radio_auto = QtWidgets.QRadioButton("自动寻找本地空盘并备份后继续（推荐）")
        self.radio_auto.setStyleSheet("font-weight: 600;")
        root.addWidget(self.radio_auto)
        self.auto_path_lbl = QtWidgets.QLabel()
        self.auto_path_lbl.setWordWrap(True)
        self.auto_path_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px; margin-left: 24px;")
        if self._auto_vol is not None:
            auto_dest = self._auto_vol.mountpoint / self._folder_name
            self.auto_path_lbl.setText(
                f"目标路径：{auto_dest}\n"
                f"（所在盘可用 {format_bytes_gb(self._auto_vol.free_bytes)}，需备份约 {format_bytes_gb(self._total_bytes)}，校验一致后才擦盘）"
            )
        else:
            self.radio_auto.setEnabled(False)
            self.auto_path_lbl.setText(
                "无可自动备份的本地磁盘空间（或仅检测到不可直接读取分区），请选择自定义目录或确认跳过。"
            )
        root.addWidget(self.auto_path_lbl)

        # Option B: Custom backup dir
        self.radio_custom = QtWidgets.QRadioButton("自选目录并新建文件夹备份")
        self.radio_custom.setEnabled(self._has_readable)
        root.addWidget(self.radio_custom)

        custom_box = QtWidgets.QWidget()
        cl = QtWidgets.QGridLayout(custom_box)
        cl.setContentsMargins(24, 0, 0, 0)
        cl.setSpacing(6)
        cl.addWidget(QtWidgets.QLabel("父目录："), 0, 0)
        self.parent_edit = QtWidgets.QLineEdit()
        self.parent_edit.setPlaceholderText("选择本地硬盘上的文件夹…")
        cl.addWidget(self.parent_edit, 0, 1)
        self.browse_btn = QtWidgets.QPushButton("浏览…")
        self.browse_btn.setCursor(CURSOR_POINTING_HAND)
        self.browse_btn.clicked.connect(self._on_browse)
        cl.addWidget(self.browse_btn, 0, 2)

        cl.addWidget(QtWidgets.QLabel("新建文件夹："), 1, 0)
        self.folder_edit = QtWidgets.QLineEdit(self._folder_name)
        cl.addWidget(self.folder_edit, 1, 1, 1, 2)

        self.custom_status_lbl = QtWidgets.QLabel("")
        self.custom_status_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
        cl.addWidget(self.custom_status_lbl, 2, 0, 1, 3)
        root.addWidget(custom_box)

        # Option C: Skip backup
        self.radio_skip = QtWidgets.QRadioButton("不备份，直接清空上述 U 盘并继续")
        root.addWidget(self.radio_skip)
        self.confirm_skip_cb = QtWidgets.QCheckBox("我已确认不需要保留上述 U 盘中的原有数据")
        self.confirm_skip_cb.setStyleSheet("margin-left: 24px; font-size: 12px;")
        root.addWidget(self.confirm_skip_cb)

        # Default selection
        if self._auto_vol is not None:
            self.radio_auto.setChecked(True)
        elif self._has_readable:
            self.radio_custom.setChecked(True)
        else:
            self.radio_skip.setChecked(True)

        # Buttons
        btns = QtWidgets.QHBoxLayout()
        btns.addStretch(1)
        self.cancel_btn = QtWidgets.QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        self.ok_btn = QtWidgets.QPushButton("确认并继续 →")
        self.ok_btn.setObjectName("PrimaryBtn")
        self.ok_btn.setCursor(CURSOR_POINTING_HAND)
        self.ok_btn.clicked.connect(self._on_accept)
        btns.addWidget(self.cancel_btn)
        btns.addWidget(self.ok_btn)
        root.addLayout(btns)

        self.radio_auto.toggled.connect(self._update_state)
        self.radio_custom.toggled.connect(self._update_state)
        self.radio_skip.toggled.connect(self._update_state)
        self.parent_edit.textChanged.connect(self._update_state)
        self.folder_edit.textChanged.connect(self._update_state)
        self.confirm_skip_cb.toggled.connect(self._update_state)

    def _on_browse(self) -> None:
        chosen = QtWidgets.QFileDialog.getExistingDirectory(self, "选择备份存放目录")
        if chosen:
            self.parent_edit.setText(chosen)
            self.radio_custom.setChecked(True)

    def _update_state(self) -> None:
        is_custom = self.radio_custom.isChecked()
        self.parent_edit.setEnabled(is_custom)
        self.browse_btn.setEnabled(is_custom)
        self.folder_edit.setEnabled(is_custom)

        is_skip = self.radio_skip.isChecked()
        self.confirm_skip_cb.setEnabled(is_skip)

        if self.radio_auto.isChecked() and self._auto_vol is not None:
            self.ok_btn.setEnabled(True)
            self.custom_status_lbl.setText("")
        elif is_custom:
            parent_txt = self.parent_edit.text().strip()
            if not parent_txt:
                self.custom_status_lbl.setText("请选择存放备份的父目录")
                self.custom_status_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
                self.ok_btn.setEnabled(False)
            else:
                ok, msg = validate_custom_backup_target(
                    Path(parent_txt),
                    self.folder_edit.text().strip(),
                    self._total_bytes,
                    self._target_disks,
                )
                self.custom_status_lbl.setText(msg)
                self.custom_status_lbl.setStyleSheet(
                    f"color: {ACCENT_SUCCESS if ok else ACCENT_ERROR}; font-size: 11px;"
                )
                self.ok_btn.setEnabled(ok)
        elif is_skip:
            self.ok_btn.setEnabled(self.confirm_skip_cb.isChecked())
        else:
            self.ok_btn.setEnabled(False)

    def _on_accept(self) -> None:
        if self.radio_auto.isChecked() and self._auto_vol is not None:
            self._decision = BackupDecision(
                mode="auto",
                dest_folder=self._auto_vol.mountpoint / self._folder_name,
            )
        elif self.radio_custom.isChecked():
            self._decision = BackupDecision(
                mode="custom",
                dest_folder=Path(self.parent_edit.text().strip()) / self.folder_edit.text().strip(),
            )
        else:
            self._decision = BackupDecision(mode="skip", confirmed_skip=True)
        self.accept()

    def get_decision(self) -> BackupDecision:
        return self._decision
