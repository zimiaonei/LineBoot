# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import sys

project_root = Path(SPECPATH).resolve().parents[1]
src_dir = project_root / "src"
icon_path = project_root / "packaging" / "icons" / "lineboot.ico"
assert icon_path.exists(), f"Missing Windows icon: {icon_path}"

datas = []
vendor_ventoy_root = project_root / "vendor" / "ventoy"
win_ventoy_dir = vendor_ventoy_root / "windows"
if win_ventoy_dir.exists():
    datas.append((str(win_ventoy_dir), "vendor/ventoy"))
elif vendor_ventoy_root.exists():
    for item in vendor_ventoy_root.iterdir():
        if item.name.lower() in ("linux", "archives"):
            continue
        if item.is_dir():
            datas.append((str(item), f"vendor/ventoy/{item.name}"))
        elif item.is_file():
            datas.append((str(item), "vendor/ventoy"))

hiddenimports = [
    "lineboot.core.platform.windows",
    "lineboot.core.platform.mock",
    "lineboot.core.ventoy_native",
    "pycdlib",
]

excludes = [
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtBluetooth",
    "PySide6.QtNetwork",
    "PySide6.QtSql",
    "PySide6.QtTest",
    "pytest",
]

a = Analysis(
    [str(src_dir / "lineboot" / "main.py")],
    pathex=[str(src_dir)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LineBoot",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    uac_admin=True,
    icon=str(icon_path),
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="LineBoot",
)
