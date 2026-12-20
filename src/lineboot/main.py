from __future__ import annotations

import argparse
import lzma
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple

from lineboot.core.fat_reader import build_minimal_fat16_image
from lineboot.core.platform.base import get_platform_backend
from lineboot.core.platform.mock import MockDiskBackend
from lineboot.core.ventoy_provider import VentoyBundle
from lineboot.ui.qt_compat import QtWidgets, enable_high_dpi, exec_app


def _seed_mock_environment(root: Path) -> Tuple[MockDiskBackend, VentoyBundle]:
    gb = 1024 ** 3
    backend = MockDiskBackend(root / "disks")
    backend.add_virtual_usb(
        "usb1",
        "SanDisk Ultra",
        64 * gb,
        initial_files={
            "资料/会议纪要.txt": b"Sample user file 1" * 1024,
            "驱动/网卡驱动说明.txt": b"Sample driver notes" * 512,
        },
        part_label="WORK_USB",
    )
    backend.add_virtual_usb("usb2", "Kingston DataTraveler", 128 * gb)
    backend.add_local_volume(root / "local_d", "fixed-d", "DATA", 500 * gb, 210 * gb)

    vdir = root / "mock_ventoy"
    (vdir / "boot").mkdir(parents=True, exist_ok=True)
    (vdir / "ventoy").mkdir(parents=True, exist_ok=True)
    boot = vdir / "boot" / "boot.img"
    core = vdir / "boot" / "core.img.xz"
    disk = vdir / "ventoy" / "ventoy.disk.img.xz"
    boot.write_bytes(b"\x00" * 512)
    core.write_bytes(lzma.compress(b"MOCK-CORE"))
    vtoy_fat = build_minimal_fat16_image(
        {
            "EFI/BOOT/BOOTX64.EFI": b"MZ-X64",
            "EFI/BOOT/BOOTAA64.EFI": b"MZ-ARM64",
        },
        volume_label="VTOYEFI",
    )
    disk.write_bytes(lzma.compress(vtoy_fat))
    bundle = VentoyBundle(vdir, "1.0.99", False, True, boot, core, disk)
    return backend, bundle


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="lineboot", description="LineBoot 全场景 GPT 装机盘工具")
    parser.add_argument("--mock", action="store_true", help="使用虚拟 U 盘演练模式启动（不接触真实磁盘）")
    parser.add_argument("--smoke-exit", action="store_true", help="渲染主窗口后自动退出（用于构建冒烟校验）")
    parser.add_argument("--no-elevate", action="store_true", help="跳过 Windows UAC 自动提权")
    args = parser.parse_args(argv)

    if os.name == "nt" and not args.mock and not args.no_elevate and not args.smoke_exit:
        from lineboot.core.platform.windows import WindowsDiskBackend, relaunch_as_admin

        if not WindowsDiskBackend().is_elevated():
            if relaunch_as_admin():
                return 0

    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LineBoot.App")
        except Exception:
            pass

    enable_high_dpi()
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("LineBoot")
    from lineboot.ui.icons import make_app_icon

    app.setWindowIcon(make_app_icon())

    from lineboot.ui.main_window import MainWindow

    tmp_ctx = None
    try:
        if args.mock:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="lineboot_mock_")
            backend, bundle = _seed_mock_environment(Path(tmp_ctx.name))
            cfg_path = Path(tmp_ctx.name) / "config.json"
            win = MainWindow(backend=backend, ventoy_bundle=bundle, config_path=cfg_path, is_mock=True)
        else:
            backend = get_platform_backend()
            win = MainWindow(backend=backend)

        win.show()
        if args.smoke_exit:
            app.processEvents()
            win.close()
            return 0
        return exec_app(app)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
