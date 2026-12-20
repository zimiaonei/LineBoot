from __future__ import annotations

import os
from typing import Any

QT_API = ""

_forced = os.environ.get("LINEBOOT_QT_API", "").strip().lower()
_order = [_forced] if _forced else ["pyside6", "pyqt6", "pyqt5"]

for _api in _order:
    try:
        if _api == "pyside6":
            from PySide6 import QtCore, QtGui, QtWidgets
            from PySide6.QtCore import Signal, Slot
            from PySide6.QtGui import QAction

            QT_API = "PySide6"
            break
        if _api == "pyqt6":
            from PyQt6 import QtCore, QtGui, QtWidgets
            from PyQt6.QtCore import pyqtSignal as Signal, pyqtSlot as Slot
            from PyQt6.QtGui import QAction

            QT_API = "PyQt6"
            break
        if _api == "pyqt5":
            from PyQt5 import QtCore, QtGui, QtWidgets
            from PyQt5.QtCore import pyqtSignal as Signal, pyqtSlot as Slot
            from PyQt5.QtWidgets import QAction

            QT_API = "PyQt5"
            break
    except ImportError:
        continue

if not QT_API:
    raise ImportError(
        "未找到可用的 Qt 绑定（请安装 PySide6、PyQt6 或银河麒麟/Ubuntu 系统包 python3-pyqt5）"
    )

Qt = QtCore.Qt


def _enum(owner: Any, group: str, name: str) -> Any:
    if hasattr(owner, name):
        return getattr(owner, name)
    grp = getattr(owner, group, None)
    if grp is not None and hasattr(grp, name):
        return getattr(grp, name)
    raise AttributeError(f"Enum {owner}.{group}.{name} not found under {QT_API}")


# Alignment flags
ALIGN_LEFT = _enum(Qt, "AlignmentFlag", "AlignLeft")
ALIGN_RIGHT = _enum(Qt, "AlignmentFlag", "AlignRight")
ALIGN_CENTER = _enum(Qt, "AlignmentFlag", "AlignCenter")
ALIGN_VCENTER = _enum(Qt, "AlignmentFlag", "AlignVCenter")
ALIGN_HCENTER = _enum(Qt, "AlignmentFlag", "AlignHCenter")

# Cursor shapes
CURSOR_POINTING_HAND = _enum(Qt, "CursorShape", "PointingHandCursor")
CURSOR_ARROW = _enum(Qt, "CursorShape", "ArrowCursor")

# Pen & brush & render hints
PEN_SOLID = _enum(Qt, "PenStyle", "SolidLine")
PEN_DASH = _enum(Qt, "PenStyle", "DashLine")
NO_PEN = _enum(Qt, "PenStyle", "NoPen")
CAP_ROUND = _enum(Qt, "PenCapStyle", "RoundCap")
JOIN_ROUND = _enum(Qt, "PenJoinStyle", "RoundJoin")
BRUSH_SOLID = _enum(Qt, "BrushStyle", "SolidPattern")
BRUSH_NONE = _enum(Qt, "BrushStyle", "NoBrush")
ANTIALIAS = _enum(QtGui.QPainter, "RenderHint", "Antialiasing")

# Widget policies & focus & scrollbars
POLICY_EXPANDING = _enum(QtWidgets.QSizePolicy, "Policy", "Expanding")
POLICY_PREFERRED = _enum(QtWidgets.QSizePolicy, "Policy", "Preferred")
POLICY_FIXED = _enum(QtWidgets.QSizePolicy, "Policy", "Fixed")
POLICY_MINIMUM = _enum(QtWidgets.QSizePolicy, "Policy", "Minimum")
SCROLL_OFF = _enum(Qt, "ScrollBarPolicy", "ScrollBarAlwaysOff")
SCROLL_AS_NEEDED = _enum(Qt, "ScrollBarPolicy", "ScrollBarAsNeeded")
FRAME_NO = _enum(QtWidgets.QFrame, "Shape", "NoFrame")
ELIDE_MIDDLE = _enum(Qt, "TextElideMode", "ElideMiddle")
ELIDE_RIGHT = _enum(Qt, "TextElideMode", "ElideRight")
EVENT_MOD_LEFT = _enum(Qt, "MouseButton", "LeftButton")

# High-DPI policy helper (Qt5 requires attribute; Qt6 enables automatically)
DIALOG_ACCEPTED = _enum(QtWidgets.QDialog, "DialogCode", "Accepted")
CHECK_CHECKED = _enum(Qt, "CheckState", "Checked")
CHECK_UNCHECKED = _enum(Qt, "CheckState", "Unchecked")
MSG_WARNING = _enum(QtWidgets.QMessageBox, "Icon", "Warning")
MSG_INFO = _enum(QtWidgets.QMessageBox, "Icon", "Information")
MSG_YES = _enum(QtWidgets.QMessageBox, "StandardButton", "Yes")
MSG_NO = _enum(QtWidgets.QMessageBox, "StandardButton", "No")
CONN_QUEUED = _enum(Qt, "ConnectionType", "QueuedConnection")
IMAGE_FORMAT_ARGB32 = _enum(QtGui.QImage, "Format", "Format_ARGB32")
BUFFER_WRITE_ONLY = _enum(QtCore.QIODevice, "OpenModeFlag", "WriteOnly")


def enable_high_dpi() -> None:
    if QT_API == "PyQt5":
        attr = getattr(Qt, "AA_EnableHighDpiScaling", None)
        if attr is not None:
            QtWidgets.QApplication.setAttribute(attr, True)
        attr2 = getattr(Qt, "AA_UseHighDpiPixmaps", None)
        if attr2 is not None:
            QtWidgets.QApplication.setAttribute(attr2, True)


def exec_app(app: QtWidgets.QApplication) -> int:
    fn = getattr(app, "exec", None) or getattr(app, "exec_")
    return int(fn())


def exec_dialog(dlg: QtWidgets.QDialog) -> int:
    fn = getattr(dlg, "exec", None) or getattr(dlg, "exec_")
    return int(fn())
