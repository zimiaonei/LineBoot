from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from lineboot.core.backup_manager import scan_disk_data
from lineboot.core.boot_guide import build_boot_guide_from_plan
from lineboot.core.models import BackupDecision, TailWriteMode, TaskResult, TaskStatus, Zone
from lineboot.core.platform.mock import MockDiskBackend
from lineboot.main import _seed_mock_environment
from lineboot.ui.main_window import MainWindow
from lineboot.ui.qt_compat import QT_API, QtWidgets
from lineboot.ui.widgets.backup_dialog import BackupDialog
from lineboot.ui.widgets.boot_guide_dialog import BootGuideDialog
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
    assert win.mix_guide_btn.isEnabled() is True

    # Save Mix-Flash tab screenshot
    env_shot = os.environ.get("LINEBOOT_SCREENSHOT_DIR", "").strip()
    screenshot_dir = Path(env_shot) if env_shot else (tmp_path / "screenshots")
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    win.grab().save(str(screenshot_dir / "ui_mix_flash.png"))

    # BootGuideDialog smoke & screenshot
    bg_dlg = BootGuideDialog(
        build_boot_guide_from_plan(win._current_plan, disk_title="混刷方案预览"),
        parent=win,
    )
    bg_dlg.setStyleSheet(win.styleSheet())
    bg_dlg.show()
    app.processEvents()
    bg_guide = bg_dlg.guide_card.current_guide()
    assert bg_guide is not None
    assert [r.part_index for r in bg_guide.rows] == list(range(1, len(bg_guide.rows) + 1))
    bg_dlg.grab().save(str(screenshot_dir / "ui_boot_guide_dialog.png"))
    bg_dlg.close()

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
    assert win.manage_panel.boot_guide_section.isVisible() is True
    assert win.manage_panel.boot_guide_btn.isVisible() is True
    mg_guide = win.manage_panel.boot_guide_card.current_guide()
    assert mg_guide is not None
    assert any(r.part_index == 2 and r.is_bootable for r in mg_guide.rows)
    extra_la = make_kylin_loongarch_iso(tmp_path / "Kylin-V10-LA64-New.iso", volume_id="Kylin-LA64-NEW")
    win.manage_panel.add_image_paths([extra_la])
    app.processEvents()
    assert win.manage_panel.plan_hint_lbl.isVisible() is True
    assert win.primary_btn.isEnabled() is True
    win.grab().save(str(screenshot_dir / "ui_manage_tab.png"))

    # Completion guide logging without modal blocking
    win.show_completion_guide_dialog = False
    win._worker_tab = 0
    win._last_flash_plan = win._current_plan
    win._on_worker_finished({"usb2": TaskResult("usb2", TaskStatus.DONE, "制作完成")})
    app.processEvents()
    assert "上机引导对照" in win.log_drawer.console.toPlainText()

    # SettingsDialog smoke
    sdlg = SettingsDialog(win.config, parent=win)
    sdlg.workers_spin.setValue(6)
    sdlg._on_save()
    assert sdlg.get_config()["max_workers"] == 6

    win.close()
    assert (screenshot_dir / "ui_mix_flash.png").exists()
    assert (screenshot_dir / "ui_boot_guide_dialog.png").exists()
    assert (screenshot_dir / "ui_backup_dialog.png").exists()
    assert (screenshot_dir / "ui_clone_tab.png").exists()
    assert (screenshot_dir / "ui_diag_tab.png").exists()
    assert (screenshot_dir / "ui_manage_tab.png").exists()


def _wait_until(app: QtWidgets.QApplication, predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            app.processEvents()
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_ui_async_io_runs_off_main_thread_without_freezing(tmp_path: Path) -> None:
    from lineboot.core.flash_engine import MixFlashEngine
    from lineboot.core.iso_inspector import inspect_image

    app = _get_app()
    backend, bundle = _seed_mock_environment(tmp_path / "async_mock_env")
    win = MainWindow(
        backend=backend,
        ventoy_bundle=bundle,
        config_path=tmp_path / "async_cfg.json",
        is_mock=False,
        async_io=True,
    )
    win.show()

    # Initial refresh_disks() runs asynchronously
    assert _wait_until(app, lambda: (not win._refreshing_disks) and len(win._disks) >= 2)
    assert len(win.disk_grid._cards) >= 2
    assert win.disk_grid.sizeHint().height() > 50
    for card in win.disk_grid._cards.values():
        assert card.thread() == app.thread()
        assert card.isVisible() is True
        assert card.height() >= 80

    # Flash usb2 and trigger another async refresh
    la_iso = make_kylin_loongarch_iso(tmp_path / "Kylin-Async-LA64.iso")
    MixFlashEngine(backend, bundle).run(
        disk_ids=["usb2"],
        images=[inspect_image(la_iso)],
        backup_decision=BackupDecision(mode="none"),
    )
    win.refresh_disks()
    assert _wait_until(app, lambda: not win._refreshing_disks)

    # Clone tab async master inspect
    win.switch_tab(1)
    c_idx = win.clone_panel.master_combo.findData("usb2")
    assert c_idx > 0
    win.clone_panel.master_combo.setCurrentIndex(c_idx)
    assert _wait_until(app, lambda: win._master_summary is not None)

    # Manage tab async inspect
    win.switch_tab(3)
    m_idx = win.manage_panel.disk_combo.findData("usb2")
    assert m_idx > 0
    win.manage_panel.disk_combo.setCurrentIndex(m_idx)
    assert _wait_until(app, lambda: win._managed_info is not None and win._managed_info.can_shrink_main is True)
    assert win.manage_panel.existing_layout.count() >= 1
    assert win.manage_panel.existing_card.sizeHint().height() > 30
    for i in range(win.manage_panel.existing_layout.count()):
        w = win.manage_panel.existing_layout.itemAt(i).widget()
        assert w is not None
        assert w.thread() == app.thread()
        assert w.isVisible() is True

    # Mix-Flash async ISO inspection
    win.switch_tab(0)
    win.add_image_paths([la_iso])
    assert _wait_until(app, lambda: len(win._images) == 1)

    # Diag tab async read
    win.switch_tab(2)
    win._on_diag_read_requested("usb2")
    assert _wait_until(app, lambda: win.diag_panel._report is not None)

    # Wait for background threads to finish cleanup before closing
    assert _wait_until(app, lambda: len(win._bg_threads) == 0)
    win.close()
    app.processEvents()
