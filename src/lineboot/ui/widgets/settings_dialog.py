from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional

from lineboot.core.ventoy_provider import import_local_ventoy_source
from lineboot.ui.qt_compat import (
    CURSOR_POINTING_HAND,
    QtWidgets,
)
from lineboot.ui.theme import ACCENT_ERROR, ACCENT_SUCCESS, TEXT_MUTED


class SettingsDialog(QtWidgets.QDialog):
    """Offline Ventoy bundle import, concurrency, and ARM64 VTOYEFI shield preferences."""

    def __init__(
        self,
        config: Dict,
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置 · Ventoy 核心包与并发策略")
        self.setMinimumWidth(480)
        self._config = dict(config)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)

        title = QtWidgets.QLabel("Ventoy 核心包（离线优先）")
        title.setStyleSheet("font-weight: 700; font-size: 13px;")
        layout.addWidget(title)

        row = QtWidgets.QHBoxLayout()
        self.ventoy_edit = QtWidgets.QLineEdit(str(self._config.get("ventoy_dir", "")))
        self.ventoy_edit.setPlaceholderText("默认自动探测 vendor/ventoy/ 目录…")
        row.addWidget(self.ventoy_edit, 1)
        btn_dir = QtWidgets.QPushButton("选目录…")
        btn_dir.setCursor(CURSOR_POINTING_HAND)
        btn_dir.clicked.connect(self._pick_dir)
        btn_zip = QtWidgets.QPushButton("导入包…")
        btn_zip.setCursor(CURSOR_POINTING_HAND)
        btn_zip.clicked.connect(self._pick_archive)
        row.addWidget(btn_dir)
        row.addWidget(btn_zip)
        layout.addLayout(row)

        self.status_lbl = QtWidgets.QLabel("支持离线选择 Ventoy 官方 .zip / .tar.gz 压缩包或已解压目录。")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
        layout.addWidget(self.status_lbl)

        # Concurrency & ARM64 shield
        form = QtWidgets.QFormLayout()
        form.setSpacing(10)
        self.workers_spin = QtWidgets.QSpinBox()
        self.workers_spin.setRange(1, 8)
        self.workers_spin.setValue(int(self._config.get("max_workers", 4)))
        form.addRow("多盘并发写入数：", self.workers_spin)
        layout.addLayout(form)

        self.shield_cb = QtWidgets.QCheckBox(
            "含华为麒麟 ARM64 独立分区时，自动隐藏 VTOYEFI/BOOTAA64.EFI 防抢引导"
        )
        self.shield_cb.setChecked(bool(self._config.get("shield_vtoyefi_arm64", True)))
        layout.addWidget(self.shield_cb)

        self.boot_log_cb = QtWidgets.QCheckBox(
            "启用引导报错自动记录（引导失败时自动写日志到 U 盘，便于诊断）"
        )
        self.boot_log_cb.setChecked(bool(self._config.get("enable_boot_logging", True)))
        layout.addWidget(self.boot_log_cb)

        btns = QtWidgets.QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QtWidgets.QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QtWidgets.QPushButton("保存")
        save_btn.setObjectName("PrimaryBtn")
        save_btn.setCursor(CURSOR_POINTING_HAND)
        save_btn.clicked.connect(self._on_save)
        btns.addWidget(cancel_btn)
        btns.addWidget(save_btn)
        layout.addLayout(btns)

    def _pick_dir(self) -> None:
        chosen = QtWidgets.QFileDialog.getExistingDirectory(self, "选择 Ventoy 解压目录")
        if not chosen:
            return
        try:
            b = import_local_ventoy_source(Path(chosen))
            self.ventoy_edit.setText(str(b.root_dir))
            self.status_lbl.setText(f"已验证 Ventoy {b.version}：{b.root_dir}")
            self.status_lbl.setStyleSheet(f"color: {ACCENT_SUCCESS}; font-size: 11px;")
        except Exception as exc:
            self.status_lbl.setText(f"导入失败：{exc}")
            self.status_lbl.setStyleSheet(f"color: {ACCENT_ERROR}; font-size: 11px;")

    def _pick_archive(self) -> None:
        chosen, _flt = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "导入 Ventoy 官方压缩包",
            "",
            "Ventoy Archive (*.zip *.tar.gz *.tgz *.tar)",
        )
        if not chosen:
            return
        try:
            b = import_local_ventoy_source(Path(chosen))
            self.ventoy_edit.setText(str(b.root_dir))
            self.status_lbl.setText(f"已解压并验证 Ventoy {b.version}：{b.root_dir}")
            self.status_lbl.setStyleSheet(f"color: {ACCENT_SUCCESS}; font-size: 11px;")
        except Exception as exc:
            self.status_lbl.setText(f"导入失败：{exc}")
            self.status_lbl.setStyleSheet(f"color: {ACCENT_ERROR}; font-size: 11px;")

    def _on_save(self) -> None:
        self._config["ventoy_dir"] = self.ventoy_edit.text().strip()
        self._config["max_workers"] = int(self.workers_spin.value())
        self._config["shield_vtoyefi_arm64"] = bool(self.shield_cb.isChecked())
        self._config["enable_boot_logging"] = bool(self.boot_log_cb.isChecked())
        self.accept()

    def get_config(self) -> Dict:
        return dict(self._config)
