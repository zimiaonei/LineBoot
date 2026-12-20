from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

from lineboot.core.backup_manager import scan_disk_data
from lineboot.core.boot_diag import clear_usb_boot_logs, collect_usb_diagnostics
from lineboot.core.boot_guide import (
    UsbBootGuide,
    build_boot_guide_from_master_summary,
    build_boot_guide_from_plan,
)
from lineboot.core.clone_engine import MasterCloneEngine, inspect_master_disk
from lineboot.core.disk_manager import IncrementalUsbManager, inspect_managed_disk
from lineboot.core.flash_engine import MixFlashEngine
from lineboot.core.iso_inspector import UnsupportedImageError, inspect_image
from lineboot.core.models import (
    BackupDecision,
    DiskInfo,
    DiskLayoutPlan,
    DiskScanReport,
    IsoInfo,
    ManagedDiskInfo,
    MasterDiskSummary,
    TailWriteMode,
    TaskProgress,
    TaskResult,
    TaskStatus,
    Zone,
)
from lineboot.core.planner import plan_disk_layout
from lineboot.core.platform.base import DiskBackend
from lineboot.core.ventoy_provider import (
    VentoyBundle,
    find_ventoy_bundle,
    load_app_config,
    save_app_config,
)
from lineboot.ui.icons import make_app_icon, make_line_icon
from lineboot.ui.qt_compat import (
    CONN_QUEUED,
    CURSOR_POINTING_HAND,
    DIALOG_ACCEPTED,
    FRAME_NO,
    POLICY_FIXED,
    SCROLL_OFF,
    QtCore,
    QtWidgets,
    Signal,
    Slot,
    exec_dialog,
)
from lineboot.ui.theme import (
    ACCENT_ERROR,
    ACCENT_WARN,
    TEXT_MUTED,
    TEXT_SECONDARY,
    build_stylesheet,
    format_bytes_gb,
)
from lineboot.ui.widgets.backup_dialog import BackupDialog
from lineboot.ui.widgets.boot_guide_dialog import BootGuideDialog
from lineboot.ui.widgets.clone_panel import ClonePanel
from lineboot.ui.widgets.diag_panel import DiagPanel
from lineboot.ui.widgets.disk_grid import DiskGridWidget
from lineboot.ui.widgets.image_list import ImageListWidget
from lineboot.ui.widgets.log_drawer import LogDrawer
from lineboot.ui.widgets.manage_panel import ManagePanel
from lineboot.ui.widgets.partition_ruler import PartitionRulerWidget
from lineboot.ui.widgets.settings_dialog import SettingsDialog


class _TaskWorker(QtCore.QObject):
    progress = Signal(object)  # TaskProgress
    log = Signal(str)
    finished = Signal(dict)  # Dict[str, TaskResult]

    def __init__(self, fn) -> None:
        super().__init__()
        self._fn = fn

    @Slot()
    def run(self) -> None:
        try:
            results = self._fn(
                progress_cb=lambda tp: self.progress.emit(tp),
                log_cb=lambda msg: self.log.emit(msg),
            )
            self.finished.emit(results)
        except Exception as exc:
            self.log.emit(f"任务异常: {exc}")
            self.finished.emit({})


class _BgWorker(QtCore.QObject):
    succeeded = Signal(str, int, object)
    failed = Signal(str, int, str)

    def __init__(self, key: str, seq: int, fn) -> None:
        super().__init__()
        self._key = key
        self._seq = seq
        self._fn = fn

    @Slot()
    def run(self) -> None:
        try:
            self.succeeded.emit(self._key, self._seq, self._fn())
        except Exception as exc:
            self.failed.emit(self._key, self._seq, str(exc))


class MainWindow(QtWidgets.QMainWindow):
    """LineBoot main window: minimalist line-art multi-tab workspace."""

    def __init__(
        self,
        backend: DiskBackend,
        ventoy_bundle: Optional[VentoyBundle] = None,
        config_path: Optional[Path] = None,
        is_mock: bool = False,
        async_io: Optional[bool] = None,
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.backend = backend
        self.config_path = config_path
        self.config = load_app_config(config_path)
        self.ventoy_bundle = ventoy_bundle or find_ventoy_bundle(config_path=config_path)
        self.is_mock = is_mock
        self._async_io = (not is_mock) if async_io is None else bool(async_io)

        self._images: List[IsoInfo] = []
        self._mode_overrides: Dict[str, TailWriteMode] = {}
        self._disks: List[DiskInfo] = []
        self._scan_reports: Dict[str, DiskScanReport] = {}
        self._current_plan: Optional[DiskLayoutPlan] = None
        self._last_flash_plan: Optional[DiskLayoutPlan] = None
        self._last_clone_summary: Optional[MasterDiskSummary] = None
        self.show_completion_guide_dialog: bool = True
        self._master_summary: Optional[MasterDiskSummary] = None
        self._managed_info: Optional[ManagedDiskInfo] = None
        self._active_tab = 0  # 0 = mix flash, 1 = clone, 2 = diag, 3 = manage
        self._worker_tab = 0
        self._pending_manage_refresh = False
        self._clear_manage_queue_on_done = False
        self._busy = False
        self._refreshing_disks = False
        self._cancel_event = threading.Event()
        self._worker_thread: Optional[QtCore.QThread] = None
        self._worker_obj: Optional[_TaskWorker] = None
        self._bg_seq: Dict[str, int] = {}
        self._bg_callbacks: Dict[tuple, tuple] = {}
        self._bg_threads: List[QtCore.QThread] = []
        self._bg_workers: List[QtCore.QObject] = []

        title_suffix = "（演练模式）" if is_mock else ""
        self.setWindowTitle(f"LineBoot · 全场景装机盘工具{title_suffix}")
        self.setWindowIcon(make_app_icon())
        self.resize(1000, 760)
        self.setMinimumSize(880, 640)
        self.setStyleSheet(build_stylesheet())

        self._build_ui()
        self._update_ventoy_pill()
        self.refresh_disks()
        self._recompute_plan()

    def _build_ui(self) -> None:
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        outer = QtWidgets.QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ── Top Bar ──
        top_bar = QtWidgets.QFrame()
        top_bar.setObjectName("TopBar")
        top_bar.setFixedHeight(48)
        tl = QtWidgets.QHBoxLayout(top_bar)
        tl.setContentsMargins(16, 0, 12, 0)
        tl.setSpacing(10)

        logo_lbl = QtWidgets.QLabel()
        logo_lbl.setPixmap(make_line_icon("logo", 18).pixmap(18, 18))
        tl.addWidget(logo_lbl)
        brand = QtWidgets.QLabel("LineBoot")
        brand.setObjectName("BrandTitle")
        tl.addWidget(brand)

        div = QtWidgets.QFrame()
        div.setObjectName("Divider")
        div.setFixedHeight(20)
        tl.addSpacing(4)
        tl.addWidget(div)
        tl.addSpacing(4)

        self.tab_mix_btn = QtWidgets.QPushButton("混刷制盘")
        self.tab_mix_btn.setObjectName("NavTab")
        self.tab_mix_btn.setProperty("active", "true")
        self.tab_mix_btn.setCursor(CURSOR_POINTING_HAND)
        self.tab_mix_btn.clicked.connect(lambda: self.switch_tab(0))
        tl.addWidget(self.tab_mix_btn)

        self.tab_manage_btn = QtWidgets.QPushButton("U盘管理")
        self.tab_manage_btn.setObjectName("NavTab")
        self.tab_manage_btn.setProperty("active", "false")
        self.tab_manage_btn.setCursor(CURSOR_POINTING_HAND)
        self.tab_manage_btn.clicked.connect(lambda: self.switch_tab(3))
        tl.addWidget(self.tab_manage_btn)

        self.tab_clone_btn = QtWidgets.QPushButton("母盘克隆")
        self.tab_clone_btn.setObjectName("NavTab")
        self.tab_clone_btn.setProperty("active", "false")
        self.tab_clone_btn.setCursor(CURSOR_POINTING_HAND)
        self.tab_clone_btn.clicked.connect(lambda: self.switch_tab(1))
        tl.addWidget(self.tab_clone_btn)

        self.tab_diag_btn = QtWidgets.QPushButton("故障诊断")
        self.tab_diag_btn.setObjectName("NavTab")
        self.tab_diag_btn.setProperty("active", "false")
        self.tab_diag_btn.setCursor(CURSOR_POINTING_HAND)
        self.tab_diag_btn.clicked.connect(lambda: self.switch_tab(2))
        tl.addWidget(self.tab_diag_btn)

        tl.addStretch(1)

        if self.is_mock:
            mock_pill = QtWidgets.QLabel("演练模式 · 虚拟盘")
            mock_pill.setObjectName("StatusPillWarn")
            mock_pill.setSizePolicy(POLICY_FIXED, POLICY_FIXED)
            tl.addWidget(mock_pill)

        self.ventoy_pill = QtWidgets.QLabel()
        self.ventoy_pill.setSizePolicy(POLICY_FIXED, POLICY_FIXED)
        tl.addWidget(self.ventoy_pill)

        self.settings_btn = QtWidgets.QPushButton()
        self.settings_btn.setObjectName("IconBtn")
        self.settings_btn.setIcon(make_line_icon("settings", 16))
        self.settings_btn.setFixedSize(30, 30)
        self.settings_btn.setCursor(CURSOR_POINTING_HAND)
        self.settings_btn.setToolTip("设置（离线 Ventoy 核心包 / 并发数 / 防冲突开关）")
        self.settings_btn.clicked.connect(self.open_settings)
        tl.addWidget(self.settings_btn)

        outer.addWidget(top_bar)

        # ── Main Scrollable Content Stack ──
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(SCROLL_OFF)
        scroll.setFrameShape(FRAME_NO)
        body_holder = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(body_holder)
        bl.setContentsMargins(20, 18, 20, 18)
        bl.setSpacing(0)

        self.stack = QtWidgets.QStackedWidget()
        self.stack.addWidget(self._build_mix_page())

        self.clone_panel = ClonePanel()
        self.clone_panel.refreshRequested.connect(self.refresh_disks)
        self.clone_panel.masterChanged.connect(self._on_master_changed)
        self.clone_panel.selectionChanged.connect(lambda _ids: self._update_bottom_bar())
        self.stack.addWidget(self.clone_panel)

        self.diag_panel = DiagPanel(self.backend)
        self.diag_panel.use_external_runner = self._async_io
        self.diag_panel.refreshRequested.connect(self.refresh_disks)
        self.diag_panel.readRequested.connect(self._on_diag_read_requested)
        self.diag_panel.clearRequested.connect(self._on_diag_clear_requested)
        self.diag_panel.disk_combo.currentIndexChanged.connect(lambda _i: self._update_bottom_bar())
        self.stack.addWidget(self.diag_panel)

        self.manage_panel = ManagePanel()
        self.manage_panel.use_external_image_loader = self._async_io
        self.manage_panel.refreshRequested.connect(self.refresh_disks)
        self.manage_panel.diskChanged.connect(self._on_manage_disk_changed)
        self.manage_panel.queueChanged.connect(self._update_bottom_bar)
        self.manage_panel.addImagesRequested.connect(self._on_manage_add_images)
        self.manage_panel.deleteTailRequested.connect(self._on_manage_delete_tail)
        self.manage_panel.deleteVentoyFileRequested.connect(self._on_manage_delete_ventoy_file)
        self.manage_panel.reclaimGapRequested.connect(self._on_manage_reclaim_gap)
        self.stack.addWidget(self.manage_panel)

        bl.addWidget(self.stack)
        scroll.setWidget(body_holder)
        outer.addWidget(scroll, 1)

        # ── Bottom Action Bar + Log Drawer ──
        bottom_bar = QtWidgets.QFrame()
        bottom_bar.setObjectName("BottomBar")
        bb_outer = QtWidgets.QVBoxLayout(bottom_bar)
        bb_outer.setContentsMargins(0, 0, 0, 0)
        bb_outer.setSpacing(0)

        cta_row = QtWidgets.QHBoxLayout()
        cta_row.setContentsMargins(20, 12, 20, 10)
        cta_row.setSpacing(12)

        self.summary_lbl = QtWidgets.QLabel("")
        self.summary_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
        cta_row.addWidget(self.summary_lbl, 1)

        self.cancel_btn = QtWidgets.QPushButton("取消任务")
        self.cancel_btn.clicked.connect(self._request_cancel)
        self.cancel_btn.hide()
        cta_row.addWidget(self.cancel_btn)

        self.primary_btn = QtWidgets.QPushButton("开始一键混刷 →")
        self.primary_btn.setObjectName("PrimaryBtn")
        self.primary_btn.setCursor(CURSOR_POINTING_HAND)
        self.primary_btn.clicked.connect(self._on_primary_clicked)
        cta_row.addWidget(self.primary_btn)
        bb_outer.addLayout(cta_row)

        self.log_drawer = LogDrawer()
        self.diag_panel.statusMessage.connect(self.log_drawer.append_log)
        bb_outer.addWidget(self.log_drawer)
        outer.addWidget(bottom_bar)

    def _build_mix_page(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        # Section 01: Image list
        h1 = QtWidgets.QHBoxLayout()
        idx1 = QtWidgets.QLabel("01")
        idx1.setObjectName("SectionIndex")
        t1 = QtWidgets.QLabel("镜像清单")
        t1.setObjectName("SectionTitle")
        s1 = QtWidgets.QLabel("·  拖入 ISO / IMG 自动识别架构与分区")
        s1.setObjectName("SectionSub")
        h1.addWidget(idx1)
        h1.addWidget(t1)
        h1.addWidget(s1)
        h1.addStretch(1)
        self.add_img_btn = QtWidgets.QPushButton("添加镜像")
        self.add_img_btn.setIcon(make_line_icon("plus", 13))
        self.add_img_btn.setCursor(CURSOR_POINTING_HAND)
        self.add_img_btn.clicked.connect(self._pick_images_dialog)
        h1.addWidget(self.add_img_btn)
        layout.addLayout(h1)

        self.image_list = ImageListWidget()
        self.image_list.filesDropped.connect(self.add_image_paths)
        self.image_list.zoneToggled.connect(self._on_zone_toggled)
        self.image_list.imageRemoved.connect(self._on_image_removed)
        layout.addWidget(self.image_list)

        # Section 02: Partition preview ruler
        h2 = QtWidgets.QHBoxLayout()
        idx2 = QtWidgets.QLabel("02")
        idx2.setObjectName("SectionIndex")
        t2 = QtWidgets.QLabel("分区预览标尺")
        t2.setObjectName("SectionTitle")
        self.ruler_sub = QtWidgets.QLabel("·  GPT · 点击末尾独立分区可重命名")
        self.ruler_sub.setObjectName("SectionSub")
        h2.addWidget(idx2)
        h2.addWidget(t2)
        h2.addWidget(self.ruler_sub)
        h2.addStretch(1)
        self.mix_guide_btn = QtWidgets.QPushButton("上机引导对照")
        self.mix_guide_btn.setCursor(CURSOR_POINTING_HAND)
        self.mix_guide_btn.setEnabled(False)
        self.mix_guide_btn.clicked.connect(self.open_plan_boot_guide)
        h2.addWidget(self.mix_guide_btn)
        layout.addLayout(h2)

        self.ruler = PartitionRulerWidget()
        self.ruler.tailLabelRenamed.connect(self._on_tail_label_renamed)
        layout.addWidget(self.ruler)

        self.plan_hint_lbl = QtWidgets.QLabel("")
        self.plan_hint_lbl.setWordWrap(True)
        self.plan_hint_lbl.setObjectName("HintLine")
        self.plan_hint_lbl.hide()
        layout.addWidget(self.plan_hint_lbl)

        # Section 03: Target USB grid
        h3 = QtWidgets.QHBoxLayout()
        idx3 = QtWidgets.QLabel("03")
        idx3.setObjectName("SectionIndex")
        t3 = QtWidgets.QLabel("目标 U 盘")
        t3.setObjectName("SectionTitle")
        s3 = QtWidgets.QLabel("·  支持多选并发（不同容量混插）")
        s3.setObjectName("SectionSub")
        h3.addWidget(idx3)
        h3.addWidget(t3)
        h3.addWidget(s3)
        h3.addStretch(1)
        self.refresh_btn = QtWidgets.QPushButton("刷新")
        self.refresh_btn.setIcon(make_line_icon("refresh", 14))
        self.refresh_btn.setCursor(CURSOR_POINTING_HAND)
        self.refresh_btn.clicked.connect(self.refresh_disks)
        h3.addWidget(self.refresh_btn)
        layout.addLayout(h3)

        self.disk_grid = DiskGridWidget()
        self.disk_grid.selectionChanged.connect(self._on_disk_selection_changed)
        layout.addWidget(self.disk_grid)
        layout.addStretch(1)
        return page

    def switch_tab(self, index: int) -> None:
        self._active_tab = index
        self.stack.setCurrentIndex(index)
        for btn, is_active in (
            (self.tab_mix_btn, index == 0),
            (self.tab_clone_btn, index == 1),
            (self.tab_diag_btn, index == 2),
            (self.tab_manage_btn, index == 3),
        ):
            btn.setProperty("active", "true" if is_active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self._update_bottom_bar()

    def _update_ventoy_pill(self) -> None:
        if self.ventoy_bundle is not None:
            self.ventoy_pill.setObjectName("StatusPillOk")
            self.ventoy_pill.setText(f"Ventoy {self.ventoy_bundle.version} 就绪")
            self.ventoy_pill.setToolTip(str(self.ventoy_bundle.root_dir))
        else:
            self.ventoy_pill.setObjectName("StatusPillWarn")
            self.ventoy_pill.setText("未配置 Ventoy")
            self.ventoy_pill.setToolTip("请点击右侧设置按钮导入离线 Ventoy 核心包")
        self.ventoy_pill.style().unpolish(self.ventoy_pill)
        self.ventoy_pill.style().polish(self.ventoy_pill)

    @Slot(str, int, object)
    def _on_bg_succeeded(self, key: str, seq: int, result: object) -> None:
        callbacks = self._bg_callbacks.pop((key, seq), None)
        if callbacks is None or self._bg_seq.get(key) != seq:
            return
        on_success, _on_error = callbacks
        if on_success is not None:
            on_success(result)

    @Slot(str, int, str)
    def _on_bg_failed(self, key: str, seq: int, msg: str) -> None:
        callbacks = self._bg_callbacks.pop((key, seq), None)
        if callbacks is None or self._bg_seq.get(key) != seq:
            return
        _on_success, on_error = callbacks
        if on_error is not None:
            on_error(msg)

    @Slot()
    def _prune_finished_bg_threads(self) -> None:
        for t, w in list(zip(self._bg_threads, self._bg_workers)):
            if not t.isRunning():
                if t in self._bg_threads:
                    self._bg_threads.remove(t)
                if w in self._bg_workers:
                    self._bg_workers.remove(w)
                w.deleteLater()
                t.deleteLater()

    def _run_bg(self, key: str, fn, on_success, on_error=None, sync: bool = False) -> None:
        seq = self._bg_seq.get(key, 0) + 1
        self._bg_seq[key] = seq
        if sync or not self._async_io:
            try:
                res = fn()
            except Exception as exc:
                if on_error is not None:
                    on_error(str(exc))
                return
            on_success(res)
            return

        self._bg_callbacks[(key, seq)] = (on_success, on_error)
        thread = QtCore.QThread(self)
        worker = _BgWorker(key, seq, fn)
        worker.moveToThread(thread)
        self._bg_threads.append(thread)
        self._bg_workers.append(worker)

        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_bg_succeeded, CONN_QUEUED)
        worker.failed.connect(self._on_bg_failed, CONN_QUEUED)
        worker.succeeded.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._prune_finished_bg_threads, CONN_QUEUED)
        thread.start()

    def _set_refresh_buttons_enabled(self, enabled: bool) -> None:
        self.refresh_btn.setEnabled(enabled)
        self.clone_panel.refresh_btn.setEnabled(enabled)
        self.diag_panel.refresh_btn.setEnabled(enabled)
        self.manage_panel.refresh_btn.setEnabled(enabled)

    def _pick_images_dialog(self) -> None:
        files, _flt = QtWidgets.QFileDialog.getOpenFileNames(
            self,
            "选择系统镜像文件",
            "",
            "System Images (*.iso *.img);;All Files (*)",
        )
        if files:
            self.add_image_paths([Path(f) for f in files])

    def add_image_paths(self, paths: List[Path]) -> None:
        existing = {str(i.path.resolve()).lower() for i in self._images}
        todo: List[Path] = []
        for p in paths:
            try:
                key = str(Path(p).resolve()).lower()
                if key in existing:
                    continue
                existing.add(key)
                todo.append(Path(p))
            except Exception as exc:
                self.log_drawer.append_log(f"读取镜像失败 {p.name}: {exc}")
                QtWidgets.QMessageBox.warning(self, "读取镜像失败", f"{p.name}\n\n{exc}")
        if not todo:
            return

        def _work():
            infos: List[IsoInfo] = []
            errs: List[tuple] = []

            def _inspect_one(p: Path):
                try:
                    return ("ok", inspect_image(p))
                except UnsupportedImageError as exc:
                    return ("err", ("不支持的镜像", p.name, str(exc)))
                except Exception as exc:
                    return ("err", ("读取镜像失败", p.name, str(exc)))

            if len(todo) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
                    outcomes = list(pool.map(_inspect_one, todo))
            else:
                outcomes = [_inspect_one(p) for p in todo]
            for kind, payload in outcomes:
                if kind == "ok":
                    infos.append(payload)
                else:
                    errs.append(payload)
            return infos, errs

        def _done(result) -> None:
            infos, errs = result
            self.add_img_btn.setEnabled(not self._busy)
            known = {str(i.path.resolve()).lower() for i in self._images}
            for info in infos:
                key = str(info.path.resolve()).lower()
                if key in known:
                    continue
                self._images.append(info)
                known.add(key)
                self.log_drawer.append_log(
                    f"已识别镜像: {info.filename} [{info.arch.display_label} / {'Ventoy主区' if info.zone == Zone.VENTOY else '末尾独立分区'} / {format_bytes_gb(info.total_size)}]"
                )
            for title, fname, msg in errs:
                self.log_drawer.append_log(f"{title} {fname}: {msg}")
                QtWidgets.QMessageBox.warning(self, title, f"{fname}\n\n{msg}")
            self.image_list.set_images(self._images, self._mode_overrides)
            self._recompute_plan()

        def _err(msg: str) -> None:
            self.add_img_btn.setEnabled(not self._busy)
            self.log_drawer.append_log(f"解析镜像失败: {msg}")
            self._update_bottom_bar()

        if self._async_io:
            self.add_img_btn.setEnabled(False)
            self.summary_lbl.setText(f"正在后台解析 {len(todo)} 个镜像…")
        self._run_bg("mix_add_images", _work, _done, _err)

    def _on_manage_add_images(self, paths: List[Path]) -> None:
        if not paths:
            return

        def _work():
            infos: List[IsoInfo] = []
            errs: List[tuple] = []
            p_list = [Path(p) for p in paths]

            def _inspect_one(p: Path):
                try:
                    return ("ok", inspect_image(p))
                except UnsupportedImageError as exc:
                    return ("err", (p.name, str(exc)))
                except Exception as exc:
                    return ("err", (p.name, str(exc)))

            if len(p_list) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(p_list))) as pool:
                    outcomes = list(pool.map(_inspect_one, p_list))
            else:
                outcomes = [_inspect_one(p) for p in p_list]
            for kind, payload in outcomes:
                if kind == "ok":
                    infos.append(payload)
                else:
                    errs.append(payload)
            return infos, errs

        def _done(result) -> None:
            infos, errs = result
            self.manage_panel.add_img_btn.setEnabled(not self._busy)
            self.manage_panel.append_inspected_images(infos, errors=errs)
            self._update_bottom_bar()

        def _err(msg: str) -> None:
            self.manage_panel.add_img_btn.setEnabled(not self._busy)
            self.log_drawer.append_log(f"解析追加镜像失败: {msg}")
            self._update_bottom_bar()

        if self._async_io:
            self.manage_panel.add_img_btn.setEnabled(False)
            self.summary_lbl.setText(f"正在后台解析 {len(paths)} 个追加镜像…")
        self._run_bg("manage_add_images", _work, _done, _err)

    def _on_zone_toggled(self, iso: IsoInfo) -> None:
        if not iso.allow_zone_switch:
            return
        iso.zone = Zone.VENTOY if iso.zone == Zone.TAIL else Zone.TAIL
        self.image_list.set_images(self._images, self._mode_overrides)
        self._recompute_plan()

    def _on_image_removed(self, iso: IsoInfo) -> None:
        self._images = [x for x in self._images if x is not iso]
        self.image_list.set_images(self._images, self._mode_overrides)
        self._recompute_plan()

    def _on_tail_label_renamed(self, iso: IsoInfo, new_label: str) -> None:
        iso.custom_label = new_label
        self._recompute_plan()

    def refresh_disks(self, sync: bool = False) -> None:
        if self._busy:
            return
        self._refreshing_disks = True
        if not sync and self._async_io:
            self._set_refresh_buttons_enabled(False)
            self.summary_lbl.setText("正在后台扫描 U 盘…")
            self.primary_btn.setEnabled(False)

        def _work():
            errors: List[str] = []
            try:
                disks = self.backend.list_usb_disks()
            except Exception as exc:
                return [], {}, [f"枚举 U 盘失败: {exc}"]
            reports: Dict[str, DiskScanReport] = {}
            for disk in disks:
                try:
                    reports[disk.disk_id] = scan_disk_data(self.backend, disk)
                except Exception as exc:
                    errors.append(f"扫描 {disk.model} 失败: {exc}")
            return disks, reports, errors

        def _done(result) -> None:
            disks, reports, errors = result
            self._refreshing_disks = False
            self._set_refresh_buttons_enabled(not self._busy)
            self._disks = disks
            self._scan_reports = reports
            for err in errors:
                self.log_drawer.append_log(err)
            self._recompute_plan()
            self.clone_panel.set_disks(self._disks, self._scan_reports)
            self.diag_panel.set_disks(self._disks)
            self.manage_panel.set_disks(self._disks)
            cur_mid = self.manage_panel.current_disk_id()
            if cur_mid:
                self._on_manage_disk_changed(cur_mid)
            else:
                self._managed_info = None
                self.manage_panel.set_managed_info(None)
            self.log_drawer.append_log(f"已刷新 U 盘列表：发现 {len(self._disks)} 个安全可移动设备")
            self._update_bottom_bar()

        def _err(msg: str) -> None:
            self._refreshing_disks = False
            self._set_refresh_buttons_enabled(not self._busy)
            self.log_drawer.append_log(f"枚举 U 盘失败: {msg}")
            self._update_bottom_bar()

        self._run_bg("refresh_disks", _work, _done, _err, sync=sync)

    def _selected_mix_disk_ids(self) -> List[str]:
        return self.disk_grid.selected_disk_ids()

    def _preview_disk_size(self) -> int:
        selected = self._selected_mix_disk_ids()
        if selected:
            sizes = [d.size_bytes for d in self._disks if d.disk_id in selected]
            if sizes:
                return min(sizes)
        if self._disks:
            return min(d.size_bytes for d in self._disks)
        return 64 * (1024 ** 3)

    def _recompute_plan(self) -> None:
        shield = bool(self.config.get("shield_vtoyefi_arm64", True))
        preview_size = self._preview_disk_size()
        if self._images:
            plan = plan_disk_layout(
                self._images,
                disk_size_bytes=preview_size,
                shield_vtoyefi_arm64=shield,
                mode_overrides=self._mode_overrides,
            )
        else:
            plan = None
        self._current_plan = plan
        self.ruler.set_plan(plan)
        self.mix_guide_btn.setEnabled(plan is not None)

        if plan is not None:
            self.ruler_sub.setText(f"·  GPT · 按 {format_bytes_gb(preview_size)} 盘实时推演（点击末尾分区可重命名）")
            if plan.warnings:
                self.plan_hint_lbl.setText("  ·  ".join(plan.warnings))
                self.plan_hint_lbl.setStyleSheet(
                    f"color: {ACCENT_ERROR if not plan.fits_disk else ACCENT_WARN}; font-size: 12px;"
                )
                self.plan_hint_lbl.show()
            else:
                self.plan_hint_lbl.hide()
            min_req = plan.min_required_disk_bytes
        else:
            self.ruler_sub.setText("·  GPT · 点击末尾独立分区可重命名")
            self.plan_hint_lbl.hide()
            min_req = 0

        self.disk_grid.set_disks(self._disks, self._scan_reports, min_required_bytes=min_req)
        self._update_bottom_bar()

    def _on_disk_selection_changed(self, _ids: List[str]) -> None:
        # Update ruler size preview without infinitely rebuilding disk_grid
        shield = bool(self.config.get("shield_vtoyefi_arm64", True))
        preview_size = self._preview_disk_size()
        if self._images:
            plan = plan_disk_layout(
                self._images,
                disk_size_bytes=preview_size,
                shield_vtoyefi_arm64=shield,
                mode_overrides=self._mode_overrides,
            )
            self._current_plan = plan
            self.ruler.set_plan(plan)
            self.mix_guide_btn.setEnabled(True)
            self.ruler_sub.setText(f"·  GPT · 按 {format_bytes_gb(preview_size)} 盘实时推演（点击末尾分区可重命名）")
        else:
            self.mix_guide_btn.setEnabled(False)
        self._update_bottom_bar()

    def open_plan_boot_guide(self) -> None:
        if self._current_plan is None:
            return
        guide = build_boot_guide_from_plan(self._current_plan, disk_title="当前混刷方案预览")
        dlg = BootGuideDialog(
            guide,
            title="上机引导对照 · BIOS 分区号说明",
            subtitle="制作完成后开机按 F8 / F11 / F12 时，请按下表分区号选择（含 Secure Boot / MOK 提示）",
            icon_name="shield",
            parent=self,
        )
        dlg.setStyleSheet(self.styleSheet())
        exec_dialog(dlg)

    def _on_master_changed(self, master_id: str) -> None:
        if not master_id:
            self._bg_seq["master_inspect"] = self._bg_seq.get("master_inspect", 0) + 1
            self._master_summary = None
            self.clone_panel.set_master_summary(None)
            self._update_bottom_bar()
            return
        if self._async_io:
            self._master_summary = None
            self.clone_panel.set_master_loading()
            self._update_bottom_bar()

        def _done(summary: MasterDiskSummary) -> None:
            self._master_summary = summary
            self.clone_panel.set_master_summary(summary)
            self._update_bottom_bar()

        def _err(msg: str) -> None:
            self._master_summary = None
            self.clone_panel.set_master_summary(None, error=msg)
            self._update_bottom_bar()

        self._run_bg(
            "master_inspect",
            lambda: inspect_master_disk(self.backend, master_id),
            _done,
            _err,
        )

    def _on_manage_disk_changed(self, disk_id: str) -> None:
        if not disk_id:
            self._bg_seq["manage_inspect"] = self._bg_seq.get("manage_inspect", 0) + 1
            self._managed_info = None
            self.manage_panel.set_managed_info(None)
            self._update_bottom_bar()
            return
        if self._async_io:
            self._managed_info = None
            self.manage_panel.set_loading()
            self._update_bottom_bar()

        def _done(info: ManagedDiskInfo) -> None:
            self._managed_info = info
            self.manage_panel.set_managed_info(info)
            self._update_bottom_bar()

        def _err(msg: str) -> None:
            self._managed_info = None
            self.manage_panel.set_managed_info(None, error=msg)
            self._update_bottom_bar()

        self._run_bg(
            "manage_inspect",
            lambda: inspect_managed_disk(self.backend, disk_id),
            _done,
            _err,
        )

    def _on_diag_read_requested(self, disk_id: str) -> None:
        if not disk_id:
            return
        self.diag_panel.set_loading("正在后台扫描 Ventoy 主区与末尾隐藏 ESP 分区日志…")

        def _done(report) -> None:
            self.diag_panel.render_report(report)
            self.log_drawer.append_log(f"已完成日志诊断：{report.disk.model}")
            self._update_bottom_bar()

        def _err(msg: str) -> None:
            self.diag_panel.show_error(msg)
            self.log_drawer.append_log(f"读取诊断日志失败：{msg}")
            self._update_bottom_bar()

        self._run_bg(
            "diag_read",
            lambda: collect_usb_diagnostics(self.backend, disk_id),
            _done,
            _err,
        )

    def _on_diag_clear_requested(self, disk_id: str) -> None:
        if not disk_id:
            return
        self.diag_panel.set_loading("正在后台清理并重置引导日志…")

        def _work():
            count = clear_usb_boot_logs(self.backend, disk_id)
            report = collect_usb_diagnostics(self.backend, disk_id)
            return count, report

        def _done(result) -> None:
            count, report = result
            self.log_drawer.append_log(f"已清理并重置 {count} 项日志/状态记录")
            self.diag_panel.render_report(report)
            self._update_bottom_bar()

        def _err(msg: str) -> None:
            self.diag_panel.show_error(msg)
            self.log_drawer.append_log(f"清理诊断日志失败：{msg}")
            self._update_bottom_bar()

        self._run_bg("diag_read", _work, _done, _err)

    def _on_manage_delete_tail(self, disk_id: str, item_id: str, reclaim_if_adjacent: bool) -> None:
        if self._busy:
            return
        shield = bool(self.config.get("shield_vtoyefi_arm64", True))
        self._cancel_event.clear()
        self._pending_manage_refresh = True
        self._clear_manage_queue_on_done = False

        def _job(progress_cb, log_cb):
            mgr = IncrementalUsbManager(self.backend)
            res = mgr.delete_tail_item(
                disk_id,
                item_id,
                reclaim_if_adjacent=reclaim_if_adjacent,
                shield_vtoyefi_arm64=shield,
                progress_cb=progress_cb,
                log_cb=log_cb,
            )
            return {disk_id: res}

        self._start_worker(_job, target_tab=3)

    def _on_manage_delete_ventoy_file(self, disk_id: str, rel_path: str) -> None:
        if self._busy:
            return
        self._cancel_event.clear()
        self._pending_manage_refresh = True
        self._clear_manage_queue_on_done = False

        def _job(progress_cb, log_cb):
            _ = progress_cb
            mgr = IncrementalUsbManager(self.backend)
            res = mgr.delete_ventoy_file(disk_id, rel_path, log_cb=log_cb)
            return {disk_id: res}

        self._start_worker(_job, target_tab=3)

    def _on_manage_reclaim_gap(self, disk_id: str) -> None:
        if self._busy:
            return
        self._cancel_event.clear()
        self._pending_manage_refresh = True
        self._clear_manage_queue_on_done = False

        def _job(progress_cb, log_cb):
            mgr = IncrementalUsbManager(self.backend)
            res = mgr.reclaim_adjacent_gap(disk_id, progress_cb=progress_cb, log_cb=log_cb)
            return {disk_id: res}

        self._start_worker(_job, target_tab=3)

    def _update_bottom_bar(self) -> None:
        if self._busy:
            self.primary_btn.setEnabled(False)
            self.cancel_btn.show()
            return
        self.cancel_btn.hide()
        if self._refreshing_disks:
            self.summary_lbl.setText("正在后台扫描 U 盘…")
            self.primary_btn.setEnabled(False)
            return

        if self._active_tab == 0:
            self.primary_btn.setText("开始一键混刷 →")
            sel_ids = self._selected_mix_disk_ids()
            dirty_cnt = sum(
                1
                for did in sel_ids
                if self._scan_reports.get(did) and self._scan_reports[did].needs_confirmation
            )
            if self.ventoy_bundle is None:
                self.summary_lbl.setText("请先在右上角「设置」中导入离线 Ventoy 核心包")
                self.primary_btn.setEnabled(False)
            elif not self._images:
                self.summary_lbl.setText("请先添加至少一个系统镜像 (.iso / .img)")
                self.primary_btn.setEnabled(False)
            elif not sel_ids:
                self.summary_lbl.setText("请勾选至少一块容量达标的目标 U 盘")
                self.primary_btn.setEnabled(False)
            else:
                note = f" · {dirty_cnt} 盘含原有数据（开始前将提示备份）" if dirty_cnt else " · 均为可安全写入空盘"
                self.summary_lbl.setText(f"已选 {len(sel_ids)} 盘{note}")
                self.primary_btn.setEnabled(True)
        elif self._active_tab == 1:
            self.primary_btn.setText("开始一键克隆 →")
            mid = self.clone_panel.current_master_id()
            tids = self.clone_panel.selected_target_ids()
            dirty_cnt = sum(
                1
                for did in tids
                if self._scan_reports.get(did) and self._scan_reports[did].needs_confirmation
            )
            if self.ventoy_bundle is None:
                self.summary_lbl.setText("请先在右上角「设置」中导入离线 Ventoy 核心包")
                self.primary_btn.setEnabled(False)
            elif not mid or self._master_summary is None:
                self.summary_lbl.setText("请选择一张有效的 Ventoy GPT 母盘")
                self.primary_btn.setEnabled(False)
            elif not tids:
                self.summary_lbl.setText("请勾选至少一块容量达标的目标 U 盘")
                self.primary_btn.setEnabled(False)
            else:
                note = f" · {dirty_cnt} 盘含原有数据（开始前将提示备份）" if dirty_cnt else ""
                self.summary_lbl.setText(f"1 母盘 → {len(tids)} 目标盘并发克隆{note}")
                self.primary_btn.setEnabled(True)
        elif self._active_tab == 3:
            self.primary_btn.setText("增量写入新镜像 →")
            ok, msg = self.manage_panel.can_apply_queue()
            self.summary_lbl.setText(msg)
            self.primary_btn.setEnabled(ok)
        else:
            self.primary_btn.setText("读取当前盘日志 →")
            did = self.diag_panel.current_disk_id()
            if not did:
                self.summary_lbl.setText("在上方选择待排查的 U 盘后读取引导报错日志")
                self.primary_btn.setEnabled(False)
            else:
                self.summary_lbl.setText("将扫描 Ventoy 主区与末尾隐藏 ESP 分区内的引导记录")
                self.primary_btn.setEnabled(True)

    def _confirm_backup_for(self, target_ids: List[str]) -> Optional[BackupDecision]:
        reports = [
            self._scan_reports[did]
            for did in target_ids
            if did in self._scan_reports
        ]
        if not any(r.needs_confirmation for r in reports):
            return BackupDecision(mode="none")
        try:
            local_vols = self.backend.list_local_backup_volumes()
        except Exception:
            local_vols = []
        dlg = BackupDialog(reports, local_vols, parent=self)
        if exec_dialog(dlg) != DIALOG_ACCEPTED:
            return None
        return dlg.get_decision()

    def _confirm_backup_and_run(self, target_ids: List[str], on_decision) -> None:
        reports = [
            self._scan_reports[did]
            for did in target_ids
            if did in self._scan_reports
        ]
        if not any(r.needs_confirmation for r in reports):
            on_decision(BackupDecision(mode="none"))
            return
        if self._async_io:
            self.primary_btn.setEnabled(False)
            self.summary_lbl.setText("正在后台扫描本机可备份磁盘…")

        def _open_dlg(local_vols) -> None:
            self._update_bottom_bar()
            dlg = BackupDialog(reports, local_vols, parent=self)
            if exec_dialog(dlg) != DIALOG_ACCEPTED:
                return
            on_decision(dlg.get_decision())

        def _err(msg: str) -> None:
            self.log_drawer.append_log(f"枚举本机备份卷失败: {msg}")
            _open_dlg([])

        self._run_bg(
            "backup_vols",
            lambda: self.backend.list_local_backup_volumes(),
            _open_dlg,
            _err,
        )

    def _on_primary_clicked(self) -> None:
        if self._active_tab == 2:
            did = self.diag_panel.current_disk_id()
            if self._async_io:
                self._on_diag_read_requested(did)
            else:
                self.diag_panel.read_current_disk()
            return
        if self._active_tab == 3:
            disk_id = self.manage_panel.current_disk_id()
            queue = self.manage_panel.queued_images()
            ok, _msg = self.manage_panel.can_apply_queue()
            if not disk_id or not queue or not ok:
                return
            overrides = self.manage_panel.mode_overrides()
            shield = bool(self.config.get("shield_vtoyefi_arm64", True))
            boot_log = bool(self.config.get("enable_boot_logging", True))
            self._cancel_event.clear()
            self._pending_manage_refresh = True
            self._clear_manage_queue_on_done = True

            def _job(progress_cb, log_cb):
                mgr = IncrementalUsbManager(self.backend)
                res = mgr.add_images(
                    disk_id=disk_id,
                    images=queue,
                    mode_overrides=overrides,
                    shield_vtoyefi_arm64=shield,
                    enable_boot_logging=boot_log,
                    progress_cb=progress_cb,
                    log_cb=log_cb,
                    cancel_event=self._cancel_event,
                )
                return {disk_id: res}

            self._start_worker(_job, target_tab=3)
            return
        if self.ventoy_bundle is None:
            self.open_settings()
            return
        if self._active_tab == 0:
            disk_ids = self._selected_mix_disk_ids()
            if not disk_ids or not self._images:
                return
            images_copy = list(self._images)
            bundle = self.ventoy_bundle
            workers = int(self.config.get("max_workers", 4))
            shield = bool(self.config.get("shield_vtoyefi_arm64", True))
            boot_log = bool(self.config.get("enable_boot_logging", True))
            overrides = dict(self._mode_overrides)
            self._last_flash_plan = self._current_plan or plan_disk_layout(
                images_copy,
                disk_size_bytes=self._preview_disk_size(),
                shield_vtoyefi_arm64=shield,
                mode_overrides=overrides,
            )

            def _start_mix(decision: BackupDecision) -> None:
                self._cancel_event.clear()

                def _job(progress_cb, log_cb):
                    eng = MixFlashEngine(self.backend, bundle, max_workers=workers)
                    return eng.run(
                        disk_ids=disk_ids,
                        images=images_copy,
                        backup_decision=decision,
                        shield_vtoyefi_arm64=shield,
                        mode_overrides=overrides,
                        progress_cb=progress_cb,
                        log_cb=log_cb,
                        cancel_event=self._cancel_event,
                        enable_boot_logging=boot_log,
                    )

                self._start_worker(_job, target_tab=0)

            self._confirm_backup_and_run(disk_ids, _start_mix)
        else:
            mid = self.clone_panel.current_master_id()
            tids = self.clone_panel.selected_target_ids()
            if not mid or not tids:
                return
            bundle = self.ventoy_bundle
            workers = int(self.config.get("max_workers", 4))
            self._last_clone_summary = self._master_summary

            def _start_clone(decision: BackupDecision) -> None:
                self._cancel_event.clear()

                def _job(progress_cb, log_cb):
                    eng = MasterCloneEngine(self.backend, bundle, max_workers=workers)
                    return eng.run(
                        master_disk_id=mid,
                        target_disk_ids=tids,
                        backup_decision=decision,
                        progress_cb=progress_cb,
                        log_cb=log_cb,
                        cancel_event=self._cancel_event,
                    )

                self._start_worker(_job, target_tab=1)

            self._confirm_backup_and_run(tids, _start_clone)

    def _start_worker(self, fn, target_tab: int = 0) -> None:
        self._busy = True
        self._worker_tab = target_tab
        self.disk_grid.set_busy(True)
        self.clone_panel.set_busy(True)
        self.manage_panel.set_busy(True)
        self.add_img_btn.setEnabled(False)
        self._set_refresh_buttons_enabled(False)
        self._update_bottom_bar()

        thread = QtCore.QThread(self)
        worker = _TaskWorker(fn)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_worker_progress, CONN_QUEUED)
        worker.log.connect(self.log_drawer.append_log, CONN_QUEUED)
        worker.finished.connect(self._on_worker_finished, CONN_QUEUED)
        worker.finished.connect(thread.quit)
        self._worker_thread = thread
        self._worker_obj = worker
        thread.start()

    @Slot(object)
    def _on_worker_progress(self, tp: TaskProgress) -> None:
        if self._worker_tab == 0:
            self.disk_grid.update_progress(tp)
        elif self._worker_tab == 3:
            self.manage_panel.update_progress(tp)
        else:
            self.clone_panel.update_progress(tp)

    @Slot(dict)
    def _on_worker_finished(self, results: Dict[str, TaskResult]) -> None:
        self._busy = False
        self.disk_grid.set_busy(False)
        self.clone_panel.set_busy(False)
        self.manage_panel.set_busy(False)
        self.add_img_btn.setEnabled(True)
        self._set_refresh_buttons_enabled(True)
        done_cnt = sum(1 for r in results.values() if r.status == TaskStatus.DONE)
        fail_cnt = sum(1 for r in results.values() if r.status == TaskStatus.FAILED)
        self.log_drawer.append_log(f"批次结束：成功 {done_cnt} 盘，失败 {fail_cnt} 盘")
        if self._pending_manage_refresh:
            self._pending_manage_refresh = False
            if self._clear_manage_queue_on_done and fail_cnt == 0 and done_cnt > 0:
                self.manage_panel.clear_queue()
            self._clear_manage_queue_on_done = False
        self.refresh_disks()
        self._update_bottom_bar()

        if done_cnt > 0:
            guide: Optional[UsbBootGuide] = None
            dlg_title = ""
            dlg_sub = ""
            if self._worker_tab == 0 and self._last_flash_plan is not None:
                guide = build_boot_guide_from_plan(
                    self._last_flash_plan,
                    disk_title=f"本次混刷完成（成功 {done_cnt} 盘）",
                )
                dlg_title = "制盘完成 · 上机引导指引"
                dlg_sub = (
                    f"已成功制作 {done_cnt} 块 U 盘（失败 {fail_cnt} 盘）"
                    " · 开机按 F8 / F11 / F12 按下表选择分区号"
                )
            elif self._worker_tab == 1 and self._last_clone_summary is not None:
                guide = build_boot_guide_from_master_summary(self._last_clone_summary)
                dlg_title = "克隆完成 · 上机引导指引"
                dlg_sub = (
                    f"已成功克隆 {done_cnt} 块 U 盘（失败 {fail_cnt} 盘）"
                    " · 开机按 F8 / F11 / F12 按下表选择分区号"
                )
            if guide is not None:
                bootable_desc = "；".join(
                    f"Partition {r.part_index}={r.name}({r.target_machine})"
                    for r in guide.rows
                    if r.is_bootable
                )
                if bootable_desc:
                    self.log_drawer.append_log(f"上机引导对照：{bootable_desc}")
                if self.show_completion_guide_dialog:
                    dlg = BootGuideDialog(
                        guide,
                        title=dlg_title,
                        subtitle=dlg_sub,
                        icon_name="check",
                        parent=self,
                    )
                    dlg.setStyleSheet(self.styleSheet())
                    exec_dialog(dlg)

    def _request_cancel(self) -> None:
        self._cancel_event.set()
        self.log_drawer.append_log("已发送取消请求，正在安全停止…")

    def open_settings(self) -> None:
        dlg = SettingsDialog(self.config, parent=self)
        if exec_dialog(dlg) == DIALOG_ACCEPTED:
            self.config = dlg.get_config()
            save_app_config(self.config, self.config_path)
            self.ventoy_bundle = find_ventoy_bundle(config_path=self.config_path)
            self._update_ventoy_pill()
            self._recompute_plan()

    def closeEvent(self, event) -> None:
        for k in list(self._bg_seq.keys()):
            self._bg_seq[k] = self._bg_seq[k] + 1
        self._bg_callbacks.clear()
        if self._worker_thread is not None and self._worker_thread.isRunning():
            self._cancel_event.set()
            self._worker_thread.quit()
            self._worker_thread.wait(3000)
        for t in list(self._bg_threads):
            if t.isRunning():
                t.quit()
                t.wait(3000)
        event.accept()
