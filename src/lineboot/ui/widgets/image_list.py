from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

from lineboot.core.models import IsoInfo, TailWriteMode, Zone
from lineboot.core.planner import choose_tail_write_mode
from lineboot.ui.icons import make_line_icon
from lineboot.ui.qt_compat import (
    ALIGN_CENTER,
    ALIGN_LEFT,
    ALIGN_VCENTER,
    CURSOR_POINTING_HAND,
    ELIDE_MIDDLE,
    POLICY_EXPANDING,
    POLICY_FIXED,
    QtCore,
    QtGui,
    QtWidgets,
    Signal,
)
from lineboot.ui.theme import (
    ACCENT_VENTOY,
    TEXT_MUTED,
    TEXT_PRIMARY,
    format_bytes_gb,
)


class ImageListWidget(QtWidgets.QFrame):
    """Drag-and-drop ISO/IMG manifest list with architecture tags and one-click zone switching."""

    filesDropped = Signal(list)  # List[Path]
    zoneToggled = Signal(object)  # IsoInfo
    imageRemoved = Signal(object)  # IsoInfo
    addClicked = Signal()

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.setAcceptDrops(True)
        self._images: List[IsoInfo] = []
        self._mode_overrides: Dict[str, TailWriteMode] = {}

        self._outer = QtWidgets.QVBoxLayout(self)
        self._outer.setContentsMargins(0, 0, 0, 0)
        self._outer.setSpacing(0)

        self._empty_box = QtWidgets.QFrame()
        self._empty_box.setObjectName("DropZone")
        self._empty_box.setMinimumHeight(96)
        eb_layout = QtWidgets.QVBoxLayout(self._empty_box)
        eb_layout.setContentsMargins(16, 18, 16, 18)
        eb_layout.setSpacing(6)
        eb_lbl = QtWidgets.QLabel("将系统镜像 (.iso / .img) 拖入此处，或点击右上角「添加镜像」")
        eb_lbl.setAlignment(ALIGN_CENTER)
        eb_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 13px; font-weight: 500;")
        eb_sub = QtWidgets.QLabel("自动识别龙芯 LoongArch64 · 华为麒麟 ARM64 · 常规/兆芯 x86_64 · 自动避开 FAT32 4GB 限制")
        eb_sub.setAlignment(ALIGN_CENTER)
        eb_sub.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
        eb_layout.addWidget(eb_lbl)
        eb_layout.addWidget(eb_sub)

        self._rows_container = QtWidgets.QWidget()
        self._rows_layout = QtWidgets.QVBoxLayout(self._rows_container)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(0)

        self._outer.addWidget(self._empty_box)
        self._outer.addWidget(self._rows_container)
        self._rows_container.hide()

    def set_images(self, images: List[IsoInfo], mode_overrides: Optional[Dict[str, TailWriteMode]] = None) -> None:
        self._images = list(images)
        self._mode_overrides = dict(mode_overrides or {})
        self._rebuild()

    def _rebuild(self) -> None:
        while self._rows_layout.count():
            item = self._rows_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        if not self._images:
            self._empty_box.show()
            self._rows_container.hide()
            return

        self._empty_box.hide()
        self._rows_container.show()

        tail_seq = 0
        for idx, iso in enumerate(self._images):
            row = QtWidgets.QFrame()
            row.setObjectName("ImageRow")
            row.setMinimumHeight(40)
            rl = QtWidgets.QHBoxLayout(row)
            rl.setContentsMargins(12, 6, 8, 6)
            rl.setSpacing(10)

            badge = QtWidgets.QLabel()
            if iso.zone == Zone.VENTOY:
                badge.setObjectName("BadgeVentoy")
                badge.setText("Ventoy 主区")
            else:
                tail_seq += 1
                badge.setObjectName("BadgeTail")
                badge.setText(f"独立分区 #{tail_seq}")
            badge.setFixedWidth(88)
            badge.setAlignment(ALIGN_CENTER)
            rl.addWidget(badge)

            name_lbl = QtWidgets.QLabel(iso.filename)
            name_lbl.setToolTip(str(iso.path))
            name_lbl.setStyleSheet("font-weight: 500;")
            name_lbl.setMinimumWidth(100)
            name_lbl.setSizePolicy(POLICY_EXPANDING, POLICY_FIXED)
            fm = name_lbl.fontMetrics()
            name_lbl.setText(fm.elidedText(iso.filename, ELIDE_MIDDLE, 260))
            rl.addWidget(name_lbl, 1)

            arch_lbl = QtWidgets.QLabel(f"{iso.arch.display_label}")
            arch_lbl.setObjectName("MonoText")
            arch_lbl.setFixedWidth(92)
            arch_lbl.setAlignment(ALIGN_CENTER)
            arch_lbl.setToolTip(iso.arch.cn_hint)
            rl.addWidget(arch_lbl)

            size_lbl = QtWidgets.QLabel(format_bytes_gb(iso.total_size))
            size_lbl.setObjectName("MonoText")
            size_lbl.setFixedWidth(68)
            size_lbl.setAlignment(ALIGN_CENTER | ALIGN_VCENTER)
            rl.addWidget(size_lbl)

            mode_lbl = QtWidgets.QLabel()
            mode_lbl.setObjectName("BadgeMode")
            mode_lbl.setFixedWidth(64)
            mode_lbl.setAlignment(ALIGN_CENTER)
            if iso.zone == Zone.VENTOY:
                mode_lbl.setText("直拷ISO")
            else:
                forced = self._mode_overrides.get(str(iso.path)) or self._mode_overrides.get(iso.filename)
                mode = choose_tail_write_mode(iso, forced=forced)
                mode_lbl.setText(mode.short_badge)
                if mode == TailWriteMode.SPLIT_BOOT_RAW_ISO:
                    mode_lbl.setToolTip("含 >4GB 文件：自动启用 64MB 引导小分区 + 原盘 ISO9660 直写")
            rl.addWidget(mode_lbl)

            if iso.allow_zone_switch:
                swap_btn = QtWidgets.QPushButton("换区")
                swap_btn.setFixedWidth(54)
                swap_btn.setCursor(CURSOR_POINTING_HAND)
                swap_btn.setToolTip("在「Ventoy 主区」与「末尾独立分区」之间切换")
                swap_btn.clicked.connect(lambda _c=False, i=iso: self.zoneToggled.emit(i))
                rl.addWidget(swap_btn)
            else:
                lock_btn = QtWidgets.QPushButton()
                lock_btn.setIcon(make_line_icon("lock", 13, "#71717A"))
                lock_btn.setText("锁定")
                lock_btn.setFixedWidth(54)
                lock_btn.setEnabled(False)
                lock_btn.setToolTip(
                    "Windows 镜像锁定在 Ventoy 主区（避免大 install.wim 不可引导）"
                    if iso.is_windows_iso
                    else "单分区 .img 镜像固定写入末尾独立分区"
                )
                rl.addWidget(lock_btn)

            rm_btn = QtWidgets.QPushButton()
            rm_btn.setObjectName("IconBtn")
            rm_btn.setIcon(make_line_icon("close", 12, "#52525B"))
            rm_btn.setFixedSize(26, 26)
            rm_btn.setCursor(CURSOR_POINTING_HAND)
            rm_btn.setToolTip("移出清单")
            rm_btn.clicked.connect(lambda _c=False, i=iso: self.imageRemoved.emit(i))
            rl.addWidget(rm_btn)

            self._rows_layout.addWidget(row)

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if any(u.toLocalFile().lower().endswith((".iso", ".img")) for u in urls):
                event.acceptProposedAction()
                self._empty_box.setObjectName("DropZoneActive")
                self._empty_box.style().unpolish(self._empty_box)
                self._empty_box.style().polish(self._empty_box)
                return
        event.ignore()

    def dragLeaveEvent(self, event: QtGui.QDragLeaveEvent) -> None:
        self._empty_box.setObjectName("DropZone")
        self._empty_box.style().unpolish(self._empty_box)
        self._empty_box.style().polish(self._empty_box)

    def dropEvent(self, event: QtGui.QDropEvent) -> None:
        self._empty_box.setObjectName("DropZone")
        self._empty_box.style().unpolish(self._empty_box)
        self._empty_box.style().polish(self._empty_box)
        paths = [
            Path(u.toLocalFile())
            for u in event.mimeData().urls()
            if u.toLocalFile().lower().endswith((".iso", ".img"))
        ]
        if paths:
            self.filesDropped.emit(paths)
            event.acceptProposedAction()
