from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from lineboot.core.backup_manager import scan_disk_data
from lineboot.core.models import BackupDecision, TailWriteMode, Zone
from lineboot.core.platform.mock import MockDiskBackend
from lineboot.main import _seed_mock_environment
from lineboot.ui.main_window import MainWindow
from lineboot.ui.qt_compat import QT_API, QtWidgets
from lineboot.ui.widgets.backup_dialog import BackupDialog
from lineboot.ui.widgets.settings_dialog import SettingsDialog
from tests.fixtures.iso_factory import (
    make_kylin_arm64_iso,
    make_kylin_loongarch_iso,
    make_windows_x64_iso,
    make_zhaoxin_linux_x64_iso,
)


def _get_app() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication([])
    return app


def test_ui_smoke_and_capture_screenshots(tmp_path: Path) -> None:
    app = _get_app()
    assert QT_API in ("PySide6", "PyQt6", "PyQt5")

    backend, bundle = _seed_mock_environment(tmp_path / "mock_env")
    # Add a 3rd under-sized 8 GB USB to verify insufficient-capacity red card
    backend.add_virtual_usb("usb3", "Old USB 8G", 8 * (1024 ** 3))

    win = MainWindow(
        backend=backend,
        ventoy_bundle=bundle,
        config_path=tmp_path / "cfg.json",
        is_mock=True,
    )
    win.show()
    app.processEvents()

    # Load 4 realistic ISOs
    win_iso = make_windows_x64_iso(tmp_path / "Win11_24H2_x64.iso")
    zx_iso = make_zhaoxin_linux_x64_iso(tmp_path / "Kylin-V10-x86_64.iso")
    la_iso = make_kylin_loongarch_iso(tmp_path / "Kylin-V10-SP1-LoongArch64.iso")
    arm_iso = make_kylin_arm64_iso(tmp_path / "Kylin-V10-ARM64.iso")
    win.add_image_paths([win_iso, zx_iso, la_iso, arm_iso])
    # Mark LA64 as split >4GB so screenshot shows diagonal architectural hatch segment too
    win._mode_overrides[str(la_iso)] = TailWriteMode.SPLIT_BOOT_RAW_ISO
    win.image_list.set_images(win._images, win._mode_overrides)
    win._recompute_plan()
    app.processEvents()

    assert len(win._images) == 4
    assert win._current_plan is not None
    assert win._current_plan.should_disable_vtoyefi_arm64 is True
    assert win.plan_hint_lbl.isVisible() is True

    # Save Mix-Flash tab screenshot
    env_shot = os.environ.get("LINEBOOT_SCREENSHOT_DIR", "").strip()
    screenshot_dir = Path(env_shot) if env_shot else (tmp_path / "screenshots")
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    win.grab().save(str(screenshot_dir / "ui_mix_flash.png"))

    # BackupDialog checks (Option C confirm gate)
    reports = [scan_disk_data(backend, d) for d in backend.list_usb_disks()]
    dlg = BackupDialog(reports, backend.list_local_backup_volumes(), parent=win)
    dlg.setStyleSheet(win.styleSheet())
    dlg.show()
    app.processEvents()
    assert dlg.radio_auto.isChecked() is True
    assert dlg.ok_btn.isEnabled() is True
    dlg.grab().save(str(screenshot_dir / "ui_backup_dialog.png"))

    dlg.radio_skip.setChecked(True)
    app.processEvents()
    assert dlg.ok_btn.isEnabled() is False
    dlg.confirm_skip_cb.setChecked(True)
    app.processEvents()
    assert dlg.ok_btn.isEnabled() is True
    dlg.close()

    # Clone panel screenshot
    win.switch_tab(1)
    # Create a quick flashed master on usb2 using MixFlashEngine
    from lineboot.core.flash_engine import MixFlashEngine

    MixFlashEngine(backend, bundle).run(
        disk_ids=["usb2"],
        images=win._images,
        backup_decision=BackupDecision(mode="none"),
    )
    win.refresh_disks()
    idx = win.clone_panel.master_combo.findData("usb2")
    assert idx > 0
    win.clone_panel.master_combo.setCurrentIndex(idx)
    app.processEvents()
    assert win._master_summary is not None
    win.grab().save(str(screenshot_dir / "ui_clone_tab.png"))

    # Diagnostics tab smoke: simulate a target boot error log on usb2 and read it
    mp1 = backend.mount_partition("usb2", 1)
    log_dir = mp1 / "LINEBOOT_LOGS"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "boot_error_1.log").write_text(
        "dmesg: Unable to find a medium containing a live file system\n",
        encoding="utf-8",
    )
    backend.unmount_partition("usb2", 1, mp1)
    win.switch_tab(2)
    d_idx = win.diag_panel.disk_combo.findData("usb2")
    assert d_idx > 0
    win.diag_panel.disk_combo.setCurrentIndex(d_idx)
    rep = win.diag_panel.read_current_disk()
    app.processEvents()
    assert rep is not None
    assert rep.summary_severity == "error"
    assert "live file system" in win.diag_panel.summary_title.text()
    win.grab().save(str(screenshot_dir / "ui_diag_tab.png"))

    # Manage tab smoke (stack index 3, backward-compatible with Clone=1 / Diag=2)
    win.switch_tab(3)
    m_idx = win.manage_panel.disk_combo.findData("usb2")
    assert m_idx > 0
    win.manage_panel.disk_combo.setCurrentIndex(m_idx)
    app.processEvents()
    assert win._managed_info is not None
    assert win._managed_info.can_shrink_main is True
    extra_la = make_kylin_loongarch_iso(tmp_path / "Kylin-V10-LA64-New.iso", volume_id="Kylin-LA64-NEW")
    win.manage_panel.add_image_paths([extra_la])
    app.processEvents()
    assert win.manage_panel.plan_hint_lbl.isVisible() is True
    assert win.primary_btn.isEnabled() is True
    win.grab().save(str(screenshot_dir / "ui_manage_tab.png"))

    # SettingsDialog smoke
    sdlg = SettingsDialog(win.config, parent=win)
    sdlg.workers_spin.setValue(6)
    sdlg._on_save()
    assert sdlg.get_config()["max_workers"] == 6

    win.close()
    assert (screenshot_dir / "ui_mix_flash.png").exists()
    assert (screenshot_dir / "ui_backup_dialog.png").exists()
    assert (screenshot_dir / "ui_clone_tab.png").exists()
    assert (screenshot_dir / "ui_diag_tab.png").exists()
    assert (screenshot_dir / "ui_manage_tab.png").exists()
