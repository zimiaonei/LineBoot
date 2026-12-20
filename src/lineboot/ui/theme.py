from __future__ import annotations

# Architectural Ink-and-Paper Minimalist Line-Art Palette
BG_CANVAS = "#FAFAFA"
BG_CARD = "#FFFFFF"
BG_MUTED = "#F4F4F5"
BG_VENTOY_TINT = "#EFF6FF"
BG_WARN_TINT = "#FFFBEB"
BG_ERROR_TINT = "#FEF2F2"
BG_SUCCESS_TINT = "#F0FDF4"

BORDER_HAIRLINE = "#D4D4D8"
BORDER_SUBTLE = "#E4E4E7"
BORDER_INK = "#111111"

TEXT_PRIMARY = "#111111"
TEXT_SECONDARY = "#52525B"
TEXT_MUTED = "#71717A"

ACCENT_VENTOY = "#1D4ED8"
ACCENT_SUCCESS = "#15803D"
ACCENT_WARN = "#B45309"
ACCENT_ERROR = "#B91C1C"

FONT_SANS = '"Microsoft YaHei UI", "Noto Sans CJK SC", "PingFang SC", "WenQuanYi Micro Hei", sans-serif'
FONT_MONO = '"Cascadia Mono", "Consolas", "DejaVu Sans Mono", monospace'


def build_stylesheet() -> str:
    return f"""
QWidget {{
    background-color: {BG_CANVAS};
    color: {TEXT_PRIMARY};
    font-family: {FONT_SANS};
    font-size: 13px;
}}

QDialog {{
    background-color: {BG_CARD};
}}

QDialog QWidget {{
    background-color: transparent;
}}

QDialog QFrame#CardWarn {{
    background-color: {BG_WARN_TINT};
}}

QDialog QFrame#Card {{
    background-color: {BG_CARD};
}}

QDialog QFrame#ImageRow {{
    background-color: {BG_CARD};
}}

QDialog QLineEdit, QDialog QComboBox, QDialog QSpinBox, QDialog QPushButton {{
    background-color: {BG_CARD};
}}

QDialog QPushButton#PrimaryBtn {{
    background-color: {BORDER_INK};
    color: #FFFFFF;
}}

QDialog QPushButton#PrimaryBtn:disabled {{
    background-color: #A1A1AA;
    color: #FAFAFA;
}}

QFrame#TopBar {{
    background-color: {BG_CARD};
    border-bottom: 1px solid {BORDER_HAIRLINE};
}}

QFrame#BottomBar {{
    background-color: {BG_CARD};
    border-top: 1px solid {BORDER_HAIRLINE};
}}

QFrame#Card {{
    background-color: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 4px;
}}

QFrame#CardActive {{
    background-color: {BG_CARD};
    border: 1.5px solid {BORDER_INK};
    border-radius: 4px;
}}

QFrame#CardWarn {{
    background-color: {BG_WARN_TINT};
    border: 1px solid {ACCENT_WARN};
    border-radius: 4px;
}}

QFrame#CardError {{
    background-color: {BG_ERROR_TINT};
    border: 1px solid {ACCENT_ERROR};
    border-radius: 4px;
}}

QFrame#DropZone {{
    background-color: {BG_CARD};
    border: 1px dashed {BORDER_HAIRLINE};
    border-radius: 4px;
}}

QFrame#DropZoneActive {{
    background-color: {BG_VENTOY_TINT};
    border: 1.5px dashed {ACCENT_VENTOY};
    border-radius: 4px;
}}

QFrame#ImageRow {{
    background-color: {BG_CARD};
    border-bottom: 1px solid {BORDER_SUBTLE};
}}

QFrame#Divider {{
    background-color: {BORDER_HAIRLINE};
    max-width: 1px;
    min-width: 1px;
}}

QLabel {{
    background-color: transparent;
}}

QLabel#BrandTitle {{
    font-size: 15px;
    font-weight: 700;
    letter-spacing: 0.5px;
    color: {TEXT_PRIMARY};
}}

QLabel#SectionIndex {{
    font-family: {FONT_MONO};
    font-size: 11px;
    font-weight: 700;
    color: {TEXT_MUTED};
    letter-spacing: 1px;
}}

QLabel#SectionTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {TEXT_PRIMARY};
}}

QLabel#SectionSub {{
    font-size: 12px;
    color: {TEXT_MUTED};
}}

QLabel#MonoText {{
    font-family: {FONT_MONO};
    font-size: 12px;
    color: {TEXT_SECONDARY};
}}

QLabel#BadgeVentoy {{
    font-family: {FONT_MONO};
    font-size: 11px;
    font-weight: 600;
    color: {ACCENT_VENTOY};
    background-color: {BG_VENTOY_TINT};
    border: 1px solid {ACCENT_VENTOY};
    border-radius: 3px;
    padding: 2px 6px;
}}

QLabel#BadgeTail {{
    font-family: {FONT_MONO};
    font-size: 11px;
    font-weight: 600;
    color: {TEXT_PRIMARY};
    background-color: {BG_MUTED};
    border: 1px solid {BORDER_INK};
    border-radius: 3px;
    padding: 2px 6px;
}}

QLabel#BadgeMode {{
    font-family: {FONT_MONO};
    font-size: 11px;
    color: {TEXT_SECONDARY};
    background-color: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 3px;
    padding: 1px 5px;
}}

QLabel#StatusPillOk {{
    font-size: 11px;
    font-weight: 600;
    color: {ACCENT_SUCCESS};
    background-color: {BG_SUCCESS_TINT};
    border: 1px solid {ACCENT_SUCCESS};
    border-radius: 3px;
    padding: 2px 8px;
}}

QLabel#StatusPillWarn {{
    font-size: 11px;
    font-weight: 600;
    color: {ACCENT_WARN};
    background-color: {BG_WARN_TINT};
    border: 1px solid {ACCENT_WARN};
    border-radius: 3px;
    padding: 2px 8px;
}}

QLabel#HintLine {{
    font-size: 12px;
    color: {TEXT_SECONDARY};
}}

QLabel#HintWarn {{
    font-size: 12px;
    color: {ACCENT_WARN};
}}

QLabel#HintError {{
    font-size: 12px;
    color: {ACCENT_ERROR};
}}

QPushButton {{
    background-color: {BG_CARD};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 4px;
    padding: 5px 12px;
    font-size: 12px;
    font-weight: 500;
}}

QPushButton:hover {{
    border-color: {BORDER_INK};
    background-color: {BG_MUTED};
}}

QPushButton:pressed {{
    background-color: {BORDER_SUBTLE};
}}

QPushButton:disabled {{
    color: #A1A1AA;
    border-color: {BORDER_SUBTLE};
    background-color: {BG_CANVAS};
}}

QPushButton#PrimaryBtn {{
    background-color: {BORDER_INK};
    color: #FFFFFF;
    border: 1px solid {BORDER_INK};
    border-radius: 4px;
    padding: 8px 20px;
    font-size: 13px;
    font-weight: 600;
}}

QPushButton#PrimaryBtn:hover {{
    background-color: #27272A;
    border-color: #27272A;
}}

QPushButton#PrimaryBtn:disabled {{
    background-color: #A1A1AA;
    border-color: #A1A1AA;
    color: #FAFAFA;
}}

QPushButton#NavTab {{
    background-color: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    border-radius: 0px;
    padding: 12px 14px;
    font-size: 13px;
    font-weight: 500;
    color: {TEXT_MUTED};
}}

QPushButton#NavTab:hover {{
    color: {TEXT_PRIMARY};
    background-color: transparent;
}}

QPushButton#NavTab[active="true"] {{
    color: {TEXT_PRIMARY};
    font-weight: 700;
    border-bottom: 2px solid {BORDER_INK};
}}

QPushButton#IconBtn {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 4px 6px;
}}

QPushButton#IconBtn:hover {{
    background-color: {BG_MUTED};
    border-color: {BORDER_HAIRLINE};
}}

QPushButton#LogToggleBtn {{
    background-color: transparent;
    border: none;
    padding: 4px 2px;
    font-family: {FONT_MONO};
    font-size: 11px;
    color: {TEXT_MUTED};
    text-align: left;
}}

QPushButton#LogToggleBtn:hover {{
    color: {TEXT_PRIMARY};
}}

QLineEdit, QComboBox, QSpinBox {{
    background-color: {BG_CARD};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 4px;
    padding: 5px 8px;
    font-size: 12px;
}}

QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{
    border-color: {BORDER_INK};
}}

QPlainTextEdit#LogConsole {{
    background-color: {BG_CARD};
    color: {TEXT_SECONDARY};
    border-top: 1px solid {BORDER_SUBTLE};
    border-left: none;
    border-right: none;
    border-bottom: none;
    font-family: {FONT_MONO};
    font-size: 11px;
    padding: 6px 10px;
}}

QScrollArea {{
    border: none;
    background-color: transparent;
}}

QProgressBar {{
    background-color: {BORDER_SUBTLE};
    border: none;
    border-radius: 1px;
    max-height: 3px;
    min-height: 3px;
}}

QProgressBar::chunk {{
    background-color: {BORDER_INK};
}}

QProgressBar#ErrorBar::chunk {{
    background-color: {ACCENT_ERROR};
}}

QProgressBar#DoneBar::chunk {{
    background-color: {ACCENT_SUCCESS};
}}

QCheckBox, QRadioButton {{
    spacing: 8px;
    background-color: transparent;
}}

QCheckBox::indicator {{
    width: 14px;
    height: 14px;
    border: 1.5px solid {BORDER_HAIRLINE};
    border-radius: 3px;
    background-color: {BG_CARD};
}}

QCheckBox::indicator:hover {{
    border-color: {BORDER_INK};
}}

QCheckBox::indicator:checked {{
    background-color: {BORDER_INK};
    border-color: {BORDER_INK};
}}

QCheckBox::indicator:disabled {{
    background-color: {BG_MUTED};
    border-color: {BORDER_SUBTLE};
}}

QRadioButton::indicator {{
    width: 13px;
    height: 13px;
    border: 1.5px solid {BORDER_HAIRLINE};
    border-radius: 8px;
    background-color: {BG_CARD};
}}

QRadioButton::indicator:hover {{
    border-color: {BORDER_INK};
}}

QRadioButton::indicator:checked {{
    width: 7px;
    height: 7px;
    border: 4.5px solid {BORDER_INK};
    border-radius: 8px;
    background-color: {BG_CARD};
}}

QRadioButton::indicator:disabled {{
    width: 13px;
    height: 13px;
    border: 1.5px solid {BORDER_SUBTLE};
    border-radius: 8px;
    background-color: {BG_MUTED};
}}
"""


def format_bytes_gb(n: int) -> str:
    if n <= 0:
        return "0 B"
    if n < 1024 ** 2:
        return f"{n / 1024:.0f} KB"
    if n < 1024 ** 3:
        return f"{n / (1024 ** 2):.0f} MB"
    return f"{n / (1024 ** 3):.1f} GB"
