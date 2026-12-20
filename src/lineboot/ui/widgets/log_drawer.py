from __future__ import annotations

from datetime import datetime
from typing import Optional

from lineboot.ui.icons import make_line_icon
from lineboot.ui.qt_compat import CURSOR_POINTING_HAND, QtWidgets
from lineboot.ui.theme import TEXT_MUTED


class LogDrawer(QtWidgets.QWidget):
    """Collapsible bottom operational log drawer (keeps main UI calm & jargon-free)."""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._expanded = False

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        bar = QtWidgets.QHBoxLayout()
        bar.setContentsMargins(16, 2, 16, 2)
        self.toggle_btn = QtWidgets.QPushButton("运行日志")
        self.toggle_btn.setObjectName("LogToggleBtn")
        self.toggle_btn.setIcon(make_line_icon("chevron_right", 12, TEXT_MUTED))
        self.toggle_btn.setCursor(CURSOR_POINTING_HAND)
        self.toggle_btn.clicked.connect(self.toggle)
        bar.addWidget(self.toggle_btn)
        bar.addStretch(1)
        layout.addLayout(bar)

        self.console = QtWidgets.QPlainTextEdit()
        self.console.setObjectName("LogConsole")
        self.console.setReadOnly(True)
        self.console.setFixedHeight(130)
        self.console.hide()
        layout.addWidget(self.console)

    def toggle(self) -> None:
        self._expanded = not self._expanded
        self.console.setVisible(self._expanded)
        self.toggle_btn.setIcon(
            make_line_icon("chevron_down" if self._expanded else "chevron_right", 12, TEXT_MUTED)
        )

    def append_log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.console.appendPlainText(f"[{ts}] {msg}")
