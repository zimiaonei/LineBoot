from __future__ import annotations

from typing import Optional

from lineboot.core.boot_guide import UsbBootGuide, format_boot_guide_text
from lineboot.ui.icons import make_line_icon
from lineboot.ui.qt_compat import (
    ALIGN_CENTER,
    ALIGN_LEFT,
    ALIGN_VCENTER,
    CURSOR_POINTING_HAND,
    FRAME_NO,
    POLICY_EXPANDING,
    POLICY_FIXED,
    POLICY_MINIMUM,
    SCROLL_AS_NEEDED,
    SCROLL_OFF,
    QtCore,
    QtWidgets,
)
from lineboot.ui.theme import (
    ACCENT_SUCCESS,
    ACCENT_VENTOY,
    ACCENT_WARN,
    BORDER_INK,
    BORDER_SUBTLE,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    format_bytes_gb,
)


class BootGuideCard(QtWidgets.QFrame):
    """Inline minimalist card showing BIOS Partition-number mapping and Secure Boot/MOK steps."""

    def __init__(
        self,
        guide: Optional[UsbBootGuide] = None,
        show_copy_btn: bool = True,
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
        self._guide: Optional[UsbBootGuide] = None
        self._show_copy_btn = show_copy_btn
        self._build_ui()
        if guide is not None:
            self.set_guide(guide)

    def _build_ui(self) -> None:
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        top_bar = QtWidgets.QFrame()
        top_bar.setStyleSheet(f"border-bottom: 1px solid {BORDER_SUBTLE}; background-color: transparent;")
        tbl = QtWidgets.QHBoxLayout(top_bar)
        tbl.setContentsMargins(14, 9, 12, 9)
        tbl.setSpacing(8)
        self.header_lbl = QtWidgets.QLabel("BIOS 启动菜单不显示分区名，请按下方分区号对应选择")
        self.header_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px; font-weight: 500; border: none;")
        tbl.addWidget(self.header_lbl, 1)

        self.copy_btn = QtWidgets.QPushButton("复制指引")
        self.copy_btn.setCursor(CURSOR_POINTING_HAND)
        self.copy_btn.clicked.connect(self._copy_guide)
        if not self._show_copy_btn:
            self.copy_btn.hide()
        tbl.addWidget(self.copy_btn)
        outer.addWidget(top_bar)

        self.rows_holder = QtWidgets.QWidget()
        self.rows_holder.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
        self.rows_layout = QtWidgets.QVBoxLayout(self.rows_holder)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(0)
        outer.addWidget(self.rows_holder)

        sb_wrap = QtWidgets.QWidget()
        swl = QtWidgets.QVBoxLayout(sb_wrap)
        swl.setContentsMargins(12, 10, 12, 12)
        swl.setSpacing(0)

        self.sb_card = QtWidgets.QFrame()
        self.sb_card.setObjectName("CardWarn")
        self.sb_card.setSizePolicy(POLICY_EXPANDING, POLICY_MINIMUM)
        sbl = QtWidgets.QVBoxLayout(self.sb_card)
        sbl.setContentsMargins(12, 10, 12, 10)
        sbl.setSpacing(5)

        sb_hdr = QtWidgets.QHBoxLayout()
        sb_hdr.setSpacing(6)
        ico = QtWidgets.QLabel()
        ico.setPixmap(make_line_icon("shield", 15, ACCENT_WARN).pixmap(15, 15))
        sb_hdr.addWidget(ico)
        sb_title = QtWidgets.QLabel("Secure Boot（安全启动）首次进入 Partition 2 蓝屏处理指引")
        sb_title.setStyleSheet(f"color: {ACCENT_WARN}; font-size: 12px; font-weight: 700;")
        sb_title.setWordWrap(True)
        sb_hdr.addWidget(sb_title, 1)
        sbl.addLayout(sb_hdr)

        self.sb_steps_layout = QtWidgets.QVBoxLayout()
        self.sb_steps_layout.setContentsMargins(0, 2, 0, 0)
        self.sb_steps_layout.setSpacing(4)
        sbl.addLayout(self.sb_steps_layout)

        swl.addWidget(self.sb_card)
        outer.addWidget(sb_wrap)

    def _clear_layout(self, layout: QtWidgets.QLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def set_guide(self, guide: Optional[UsbBootGuide]) -> None:
        self._guide = guide
        self._clear_layout(self.rows_layout)
        self._clear_layout(self.sb_steps_layout)
        self.copy_btn.setText("复制指引")
        self.copy_btn.setEnabled(guide is not None)

        if guide is None:
            empty = QtWidgets.QLabel("暂无引导对照信息")
            empty.setAlignment(ALIGN_CENTER)
            empty.setMinimumHeight(48)
            empty.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px;")
            self.rows_layout.addWidget(empty)
            self.sb_card.hide()
            self.rows_layout.activate()
            self.rows_holder.updateGeometry()
            self.updateGeometry()
            return

        total_rows = len(guide.rows)
        for idx, row in enumerate(guide.rows):
            row_frame = QtWidgets.QFrame()
            row_frame.setObjectName("ImageRow")
            if idx == total_rows - 1:
                row_frame.setStyleSheet("QFrame#ImageRow { border-bottom: none; }")
            rl = QtWidgets.QHBoxLayout(row_frame)
            rl.setContentsMargins(12, 8, 12, 8)
            rl.setSpacing(10)

            p_lbl = QtWidgets.QLabel(f"Partition {row.part_index}")
            p_lbl.setObjectName("MonoText")
            p_lbl.setFixedWidth(96)
            p_lbl.setAlignment(ALIGN_LEFT | ALIGN_VCENTER)
            if row.part_index == 2 and row.is_bootable:
                p_color = ACCENT_VENTOY
                p_weight = "700"
            elif row.is_bootable:
                p_color = TEXT_PRIMARY
                p_weight = "700"
            else:
                p_color = TEXT_MUTED
                p_weight = "500"
            p_lbl.setStyleSheet(f"color: {p_color}; font-weight: {p_weight}; font-size: 12px;")
            rl.addWidget(p_lbl)

            badge = QtWidgets.QLabel(row.role_badge)
            badge.setFixedWidth(116)
            badge.setAlignment(ALIGN_CENTER)
            badge.setSizePolicy(POLICY_FIXED, POLICY_FIXED)
            if row.part_index == 2 and row.is_bootable:
                badge.setObjectName("BadgeVentoy")
            elif row.is_bootable:
                badge.setObjectName("BadgeTail")
            else:
                badge.setObjectName("BadgeMode")
            rl.addWidget(badge)

            mid = QtWidgets.QWidget()
            ml = QtWidgets.QVBoxLayout(mid)
            ml.setContentsMargins(0, 0, 0, 0)
            ml.setSpacing(2)
            name_txt = row.name
            if row.size_bytes > 0:
                name_txt = f"{row.name}  ({format_bytes_gb(row.size_bytes)})"
            name_lbl = QtWidgets.QLabel(name_txt)
            name_lbl.setWordWrap(True)
            name_lbl.setStyleSheet(
                f"color: {TEXT_PRIMARY if row.is_bootable else TEXT_SECONDARY}; "
                f"font-weight: {'600' if row.is_bootable else '500'}; font-size: 12px;"
            )
            ml.addWidget(name_lbl)
            if row.note:
                note_lbl = QtWidgets.QLabel(row.note)
                note_lbl.setWordWrap(True)
                note_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
                ml.addWidget(note_lbl)
            rl.addWidget(mid, 1)

            target_lbl = QtWidgets.QLabel(row.target_machine)
            target_lbl.setFixedWidth(175)
            target_lbl.setWordWrap(True)
            target_lbl.setAlignment(ALIGN_LEFT | ALIGN_VCENTER)
            if row.part_index == 2 and row.is_bootable:
                t_style = f"color: {ACCENT_VENTOY}; font-weight: 600; font-size: 12px;"
            elif row.is_bootable:
                t_style = f"color: {TEXT_PRIMARY}; font-weight: 600; font-size: 12px;"
            else:
                t_style = f"color: {TEXT_MUTED}; font-size: 11px;"
            target_lbl.setStyleSheet(t_style)
            rl.addWidget(target_lbl)

            self.rows_layout.addWidget(row_frame)

        self.sb_card.show()
        for step in guide.secure_boot_steps:
            step_lbl = QtWidgets.QLabel(f"• {step}")
            step_lbl.setWordWrap(True)
            step_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px;")
            self.sb_steps_layout.addWidget(step_lbl)

        self.rows_layout.activate()
        self.sb_steps_layout.activate()
        self.rows_holder.updateGeometry()
        self.sb_card.updateGeometry()
        self.updateGeometry()

    def current_guide(self) -> Optional[UsbBootGuide]:
        return self._guide

    def _copy_guide(self) -> None:
        if self._guide is None:
            return
        cb = QtWidgets.QApplication.clipboard()
        if cb is not None:
            cb.setText(format_boot_guide_text(self._guide))
        self.copy_btn.setText("已复制")
        QtCore.QTimer.singleShot(1800, lambda: self.copy_btn.setText("复制指引"))


class BootGuideDialog(QtWidgets.QDialog):
    """Modal dialog displaying BIOS partition-number table, tips, and Secure Boot/MOK steps."""

    def __init__(
        self,
        guide: UsbBootGuide,
        title: str = "上机引导指引 · BIOS 分区号对照",
        subtitle: str = "",
        icon_name: str = "check",
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(680)
        self.resize(740, 560)
        self._guide = guide
        self._build_ui(title, subtitle, icon_name)

    def _build_ui(self, title: str, subtitle: str, icon_name: str) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        hdr = QtWidgets.QHBoxLayout()
        hdr.setSpacing(10)
        ico_color = ACCENT_SUCCESS if icon_name == "check" else BORDER_INK
        ico = QtWidgets.QLabel()
        ico.setPixmap(make_line_icon(icon_name, 20, ico_color).pixmap(20, 20))
        hdr.addWidget(ico)

        title_box = QtWidgets.QVBoxLayout()
        title_box.setSpacing(2)
        t_lbl = QtWidgets.QLabel(title)
        t_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 14px; font-weight: 700;")
        title_box.addWidget(t_lbl)
        if subtitle:
            sub_lbl = QtWidgets.QLabel(subtitle)
            sub_lbl.setWordWrap(True)
            sub_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
            title_box.addWidget(sub_lbl)
        hdr.addLayout(title_box, 1)
        root.addLayout(hdr)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(FRAME_NO)
        scroll.setHorizontalScrollBarPolicy(SCROLL_OFF)
        scroll.setVerticalScrollBarPolicy(SCROLL_AS_NEEDED)

        body = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 2, 0)
        bl.setSpacing(10)

        self.guide_card = BootGuideCard(guide=self._guide, show_copy_btn=False, parent=body)
        bl.addWidget(self.guide_card)

        if self._guide.general_tips:
            tips_box = QtWidgets.QVBoxLayout()
            tips_box.setContentsMargins(2, 0, 2, 0)
            tips_box.setSpacing(3)
            for tip in self._guide.general_tips:
                tl = QtWidgets.QLabel(f"· {tip}")
                tl.setWordWrap(True)
                tl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px;")
                tips_box.addWidget(tl)
            bl.addLayout(tips_box)
        bl.addStretch(1)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        footer = QtWidgets.QHBoxLayout()
        footer.setSpacing(10)
        self.copy_status_lbl = QtWidgets.QLabel("")
        self.copy_status_lbl.setStyleSheet(f"color: {ACCENT_SUCCESS}; font-size: 11px;")
        footer.addWidget(self.copy_status_lbl)

        self.copy_btn = QtWidgets.QPushButton("复制文字指引")
        self.copy_btn.setCursor(CURSOR_POINTING_HAND)
        self.copy_btn.clicked.connect(self._on_copy)
        footer.addWidget(self.copy_btn)

        footer.addStretch(1)

        self.ok_btn = QtWidgets.QPushButton("我知道了")
        self.ok_btn.setObjectName("PrimaryBtn")
        self.ok_btn.setCursor(CURSOR_POINTING_HAND)
        self.ok_btn.clicked.connect(self.accept)
        footer.addWidget(self.ok_btn)
        root.addLayout(footer)

    def _on_copy(self) -> None:
        cb = QtWidgets.QApplication.clipboard()
        if cb is not None:
            cb.setText(format_boot_guide_text(self._guide))
        self.copy_status_lbl.setText("已复制到剪贴板")
        QtCore.QTimer.singleShot(2000, lambda: self.copy_status_lbl.setText(""))
