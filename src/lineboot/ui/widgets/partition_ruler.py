from __future__ import annotations

from typing import List, Optional, Tuple

from lineboot.core.models import DiskLayoutPlan, ManagedDiskInfo, PlannedPartition, TailWriteMode
from lineboot.ui.qt_compat import (
    ALIGN_CENTER,
    ANTIALIAS,
    BRUSH_NONE,
    BRUSH_SOLID,
    CURSOR_ARROW,
    CURSOR_POINTING_HAND,
    ELIDE_RIGHT,
    EVENT_MOD_LEFT,
    PEN_DASH,
    PEN_SOLID,
    POLICY_EXPANDING,
    POLICY_FIXED,
    QtCore,
    QtGui,
    QtWidgets,
    Signal,
)
from lineboot.ui.theme import (
    ACCENT_ERROR,
    ACCENT_VENTOY,
    BG_CARD,
    BG_ERROR_TINT,
    BG_MUTED,
    BG_VENTOY_TINT,
    BORDER_HAIRLINE,
    BORDER_INK,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    format_bytes_gb,
)


class _SegmentHit:
    def __init__(self, rect: QtCore.QRectF, title: str, detail: str, part: Optional[PlannedPartition]) -> None:
        self.rect = rect
        self.title = title
        self.detail = detail
        self.part = part


class PartitionRulerWidget(QtWidgets.QWidget):
    """Minimalist 1px architectural GPT partition proportion ruler with hover tooltip & click-to-rename."""

    tailLabelRenamed = Signal(object, str)  # (IsoInfo, new_label)

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._plan: Optional[DiskLayoutPlan] = None
        self._managed: Optional[ManagedDiskInfo] = None
        self._hits: List[_SegmentHit] = []
        self.setMinimumHeight(74)
        self.setMaximumHeight(84)
        self.setSizePolicy(POLICY_EXPANDING, POLICY_FIXED)
        self.setMouseTracking(True)

    def set_plan(self, plan: Optional[DiskLayoutPlan]) -> None:
        self._plan = plan
        self._managed = None
        self.update()

    def set_managed_disk(self, info: Optional[ManagedDiskInfo]) -> None:
        self._managed = info
        self._plan = None
        self.update()

    def _draw_diagonal_hatch(self, painter: QtGui.QPainter, rect: QtCore.QRectF, color: QtGui.QColor) -> None:
        painter.save()
        painter.setClipRect(rect)
        pen = QtGui.QPen(color, 1.0, PEN_SOLID)
        painter.setPen(pen)
        step = 7.0
        h = rect.height()
        x = rect.left() - h
        while x < rect.right() + h:
            painter.drawLine(
                QtCore.QPointF(x, rect.bottom()),
                QtCore.QPointF(x + h, rect.top()),
            )
            x += step
        painter.restore()

    def _layout_entries_to_segments(
        self,
        bar_rect: QtCore.QRectF,
        entries: List[Tuple[int, str, str, str, str, Optional[PlannedPartition]]],
    ) -> List[Tuple[_SegmentHit, str, str, str]]:
        if not entries:
            return []
        total_w = bar_rect.width()
        min_widths: List[float] = []
        for _wb, kind, _p, _s, _t, _part in entries:
            if kind == "efi":
                min_widths.append(24.0)
            elif kind == "tail_stub":
                min_widths.append(22.0)
            elif kind == "free_gap":
                min_widths.append(min(68.0, total_w * 0.12))
            elif kind == "ventoy":
                min_widths.append(min(150.0, total_w * 0.28))
            else:
                min_widths.append(min(112.0, total_w * 0.16))

        sum_min = sum(min_widths)
        total_weight = float(sum(max(1, e[0]) for e in entries))
        raw_widths = [total_w * (max(1, e[0]) / total_weight) for e in entries]

        if sum_min < total_w:
            adj = [max(mw, rw) for mw, rw in zip(min_widths, raw_widths)]
            excess = sum(adj) - total_w
            if excess > 0:
                flex_indices = [i for i, (a, mw) in enumerate(zip(adj, min_widths)) if a > mw + 0.5]
                flex_sum = sum(adj[i] - min_widths[i] for i in flex_indices)
                if flex_sum > 0:
                    for i in flex_indices:
                        take = excess * ((adj[i] - min_widths[i]) / flex_sum)
                        adj[i] -= take
            widths = adj
        else:
            scale = total_w / max(1.0, sum_min)
            widths = [mw * scale for mw in min_widths]

        out: List[Tuple[_SegmentHit, str, str, str]] = []
        cur_x = bar_rect.left()
        for idx, (ent, w) in enumerate(zip(entries, widths)):
            _wb, kind, prim, sub, tip, part = ent
            if idx == len(entries) - 1:
                w = max(1.0, bar_rect.right() - cur_x)
            seg_rect = QtCore.QRectF(cur_x, bar_rect.top(), w, bar_rect.height())
            out.append((_SegmentHit(seg_rect, prim, tip, part), kind, prim, sub))
            cur_x += w
        return out

    def _build_managed_segments(self, bar_rect: QtCore.QRectF) -> List[Tuple[_SegmentHit, str, str, str]]:
        info = self._managed
        if info is None or info.disk.size_bytes <= 0:
            return []
        entries: List[Tuple[int, str, str, str, str, Optional[PlannedPartition]]] = []
        fs_label = info.ventoy_fs or "未知"
        if info.can_shrink_main:
            sub = f"{fs_label} · 可压缩 {format_bytes_gb(info.ventoy_shrinkable_bytes)}"
            tip_extra = f"\n可无损压缩: {format_bytes_gb(info.ventoy_shrinkable_bytes)}"
        else:
            sub = f"{fs_label} · 不可缩容"
            tip_extra = "\n不支持无损缩容"
        entries.append(
            (
                max(info.ventoy_size_bytes, 1),
                "ventoy",
                f"Ventoy 主区 · {format_bytes_gb(info.ventoy_size_bytes)}",
                sub,
                f"GPT Partition 1 · Ventoy 主区 ({fs_label})\n"
                f"总容量: {format_bytes_gb(info.ventoy_size_bytes)}\n"
                f"已用: {format_bytes_gb(info.ventoy_used_bytes)} ({len(info.ventoy_files)} 个文件){tip_extra}",
                None,
            )
        )
        entries.append(
            (
                max(info.vtoyefi_part.size_bytes, 1),
                "efi",
                "EF",
                "32M",
                "GPT Partition 2 · VTOYEFI (32 MB FAT16 ESP)\n"
                + ("已隐藏 BOOTAA64.EFI 防抢引导" if info.vtoyefi_arm64_disabled else "Ventoy UEFI 引导核心"),
                None,
            )
        )

        # Merge tail items & free gaps in physical LBA order
        timeline: List[Tuple[int, str, object]] = []
        for it in info.tail_items:
            timeline.append((it.start_lba, "item", it))
        for g in info.free_gaps:
            timeline.append((g.start_lba, "gap", g))
        timeline.sort(key=lambda t: t[0])

        for _lba, tkind, obj in timeline:
            if tkind == "gap":
                g = obj
                adj_note = "（紧邻 VTOYEFI，可回收至主区）" if g.adjacent_to_vtoyefi else "（可直接复用）"
                entries.append(
                    (
                        max(g.size_bytes, 1),
                        "free_gap",
                        f"空位 · {format_bytes_gb(g.size_bytes)}",
                        "未分配",
                        f"盘尾未分配空位\n容量: {format_bytes_gb(g.size_bytes)}\n{adj_note}",
                        None,
                    )
                )
            else:
                it = obj
                if it.write_mode == TailWriteMode.SPLIT_BOOT_RAW_ISO:
                    entries.append(
                        (
                            64 * 1024 * 1024,
                            "tail_stub",
                            "B",
                            "64M",
                            f"引导小分区 · {it.display_name}-BOOT\n架构: {it.arch.display_label}",
                            None,
                        )
                    )
                    iso_bytes = max(1, it.size_bytes - 64 * 1024 * 1024)
                    entries.append(
                        (
                            iso_bytes,
                            "tail_hatch",
                            it.display_name,
                            f"{it.arch.display_label} · 双区",
                            f"双区原盘镜像 · {it.display_name}\n架构: {it.arch.display_label}\n总容量: {format_bytes_gb(it.size_bytes)}\n分区号: {it.part_indices}",
                            None,
                        )
                    )
                elif it.write_mode == TailWriteMode.RAW_PARTITION:
                    entries.append(
                        (
                            max(it.size_bytes, 1),
                            "tail_hatch",
                            it.display_name,
                            f"RAW · {format_bytes_gb(it.size_bytes)}",
                            f"RAW 分区 · {it.display_name}\n容量: {format_bytes_gb(it.size_bytes)}\n分区号: {it.part_indices}",
                            None,
                        )
                    )
                else:
                    entries.append(
                        (
                            max(it.size_bytes, 1),
                            "tail_fat",
                            f"{it.display_name}",
                            f"{it.arch.display_label} · {format_bytes_gb(it.size_bytes)}",
                            f"独立分区 · {it.display_name}\n架构: {it.arch.display_label}\n容量: {format_bytes_gb(it.size_bytes)}\n策略: FAT32 ESP\n分区号: {it.part_indices}",
                            None,
                        )
                    )

        return self._layout_entries_to_segments(bar_rect, entries)

    def _build_layout_segments(self, bar_rect: QtCore.QRectF) -> List[Tuple[_SegmentHit, str, str, str]]:
        """Return list of (hit, kind, primary_text, sub_text)."""
        plan = self._plan
        if plan is None or plan.disk_size_bytes <= 0:
            return []

        entries: List[Tuple[int, str, str, str, str, Optional[PlannedPartition]]] = []
        # (weight_bytes, kind, primary, sub, tooltip, part)
        v_bytes = max(0, plan.ventoy_main_bytes)
        if plan.fits_disk:
            entries.append(
                (
                    max(v_bytes, 1),
                    "ventoy",
                    f"Ventoy 主区 · {format_bytes_gb(v_bytes)}",
                    f"NTFS · {len(plan.ventoy_images)} 个镜像",
                    f"GPT Partition 1 · Ventoy 主区 (NTFS)\n容量: {format_bytes_gb(v_bytes)}\n镜像数: {len(plan.ventoy_images)}（常规/兆芯 x86）\n支持后续无损压缩并切分新独立分区",
                    None,
                )
            )
        else:
            entries.append(
                (
                    max(plan.min_required_disk_bytes // 3, 1),
                    "error",
                    f"容量不足 · 差 {format_bytes_gb(plan.shortfall_bytes)}",
                    "请更换更大 U 盘",
                    f"需要至少 {format_bytes_gb(plan.min_required_disk_bytes)}，当前盘 {format_bytes_gb(plan.disk_size_bytes)}",
                    None,
                )
            )

        entries.append(
            (
                plan.ventoy_efi_bytes,
                "efi",
                "EF",
                "32M",
                "GPT Partition 2 · VTOYEFI (32 MB FAT16 ESP)\n"
                + ("已启用防冲突：隐藏 BOOTAA64.EFI" if plan.should_disable_vtoyefi_arm64 else "Ventoy UEFI 引导核心"),
                None,
            )
        )

        for tp in plan.tail_partitions:
            if tp.role == "tail_boot_stub":
                kind = "tail_stub"
                short_txt = "B"
                sub = "64M"
                tip = f"独立引导小分区 · {tp.name}\n64 MB FAT32 ESP（原厂签名 EFI + 链式跳转）"
            elif tp.role == "tail_raw_iso":
                kind = "tail_hatch"
                short_txt = tp.arch.cn_hint if tp.arch.cn_hint != "通用" else tp.name[:8]
                sub = format_bytes_gb(tp.size_bytes)
                tip = f"原盘直写分区 · {tp.name}\n容量: {format_bytes_gb(tp.size_bytes)}\n策略: ISO9660 原盘直写（绕过 FAT32 4GB 限制）\n点击可修改分区名称"
            elif tp.role == "tail_raw_img":
                kind = "tail_hatch"
                short_txt = tp.name[:10]
                sub = format_bytes_gb(tp.size_bytes)
                tip = f"RAW 镜像分区 · {tp.name}\n容量: {format_bytes_gb(tp.size_bytes)}\n点击可修改分区名称"
            else:
                kind = "tail_fat"
                short_tag = tp.arch.cn_hint.replace("华为", "") if tp.arch.cn_hint != "通用" else tp.name[:10]
                short_txt = f"{short_tag} {format_bytes_gb(tp.size_bytes)}"
                sub = "FAT32 ESP"
                tip = f"独立分区 · {tp.name}\n架构: {tp.arch.display_label}\n容量: {format_bytes_gb(tp.size_bytes)}\n策略: 单 FAT32 释放并设为 ESP（Windows 不弹多余盘符）\n点击可修改分区名称"
            entries.append((tp.size_bytes, kind, short_txt, sub, tip, tp))

        return self._layout_entries_to_segments(bar_rect, entries)

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(ANTIALIAS, True)
        rect = self.rect()
        bar_rect = QtCore.QRectF(1.0, 2.0, max(10.0, rect.width() - 2.0), 48.0)

        self._hits = []
        is_managed = self._managed is not None
        if (self._managed is None or self._managed.disk.size_bytes <= 0) and (
            self._plan is None or self._plan.disk_size_bytes <= 0
        ):
            painter.setPen(QtGui.QPen(QtGui.QColor(BORDER_HAIRLINE), 1.0, PEN_SOLID))
            painter.setBrush(QtGui.QBrush(QtGui.QColor(BG_CARD), BRUSH_SOLID))
            painter.drawRoundedRect(bar_rect, 3.0, 3.0)
            painter.setPen(QtGui.QColor(TEXT_MUTED))
            font = painter.font()
            font.setPointSize(9)
            painter.setFont(font)
            painter.drawText(bar_rect, ALIGN_CENTER, "添加镜像或插入 U 盘后实时推演 GPT 分区布局")
            painter.end()
            return

        segs = self._build_managed_segments(bar_rect) if is_managed else self._build_layout_segments(bar_rect)
        for hit, kind, prim, sub in segs:
            self._hits.append(hit)
            sr = hit.rect
            if kind == "ventoy":
                painter.setBrush(QtGui.QBrush(QtGui.QColor(BG_VENTOY_TINT), BRUSH_SOLID))
                painter.setPen(QtGui.QPen(QtGui.QColor(ACCENT_VENTOY), 1.0, PEN_SOLID))
                painter.drawRect(sr)
                text_color = QtGui.QColor(ACCENT_VENTOY)
            elif kind == "error":
                painter.setBrush(QtGui.QBrush(QtGui.QColor(BG_ERROR_TINT), BRUSH_SOLID))
                painter.setPen(QtGui.QPen(QtGui.QColor(ACCENT_ERROR), 1.0, PEN_SOLID))
                painter.drawRect(sr)
                self._draw_diagonal_hatch(painter, sr, QtGui.QColor("#FECACA"))
                text_color = QtGui.QColor(ACCENT_ERROR)
            elif kind == "efi":
                painter.setBrush(QtGui.QBrush(QtGui.QColor(BORDER_INK), BRUSH_SOLID))
                painter.setPen(QtGui.QPen(QtGui.QColor(BORDER_INK), 1.0, PEN_SOLID))
                painter.drawRect(sr)
                text_color = QtGui.QColor("#FFFFFF")
            elif kind == "tail_stub":
                painter.setBrush(QtGui.QBrush(QtGui.QColor("#3F3F46"), BRUSH_SOLID))
                painter.setPen(QtGui.QPen(QtGui.QColor(BORDER_INK), 1.0, PEN_SOLID))
                painter.drawRect(sr)
                text_color = QtGui.QColor("#FFFFFF")
            elif kind == "tail_hatch":
                painter.setBrush(QtGui.QBrush(QtGui.QColor(BG_CARD), BRUSH_SOLID))
                painter.setPen(QtGui.QPen(QtGui.QColor(BORDER_INK), 1.0, PEN_SOLID))
                painter.drawRect(sr)
                self._draw_diagonal_hatch(painter, sr, QtGui.QColor("#E4E4E7"))
                text_color = QtGui.QColor(TEXT_PRIMARY)
            elif kind == "free_gap":
                painter.setBrush(QtGui.QBrush(QtGui.QColor(BG_CARD), BRUSH_SOLID))
                painter.setPen(QtGui.QPen(QtGui.QColor(TEXT_MUTED), 1.0, PEN_DASH))
                painter.drawRect(sr)
                text_color = QtGui.QColor(TEXT_SECONDARY)
            else:
                painter.setBrush(QtGui.QBrush(QtGui.QColor(BG_MUTED), BRUSH_SOLID))
                painter.setPen(QtGui.QPen(QtGui.QColor(BORDER_INK), 1.0, PEN_SOLID))
                painter.drawRect(sr)
                text_color = QtGui.QColor(TEXT_PRIMARY)

            # Text labels
            painter.setPen(text_color)
            f_main = painter.font()
            f_main.setPointSize(9 if sr.width() >= 60 else 8)
            f_main.setBold(kind in ("ventoy", "efi", "error"))
            painter.setFont(f_main)
            if sr.width() >= 72:
                top_r = QtCore.QRectF(sr.left() + 4, sr.top() + 6, sr.width() - 8, 20)
                bot_r = QtCore.QRectF(sr.left() + 4, sr.top() + 25, sr.width() - 8, 17)
                elided_prim = painter.fontMetrics().elidedText(prim, ELIDE_RIGHT, int(max(12, sr.width() - 10)))
                painter.drawText(top_r, ALIGN_CENTER, elided_prim)
                f_sub = painter.font()
                f_sub.setPointSize(8)
                f_sub.setBold(False)
                painter.setFont(f_sub)
                painter.setPen(text_color if kind in ("efi", "tail_stub", "ventoy", "error") else QtGui.QColor(TEXT_SECONDARY))
                elided_sub = painter.fontMetrics().elidedText(sub, ELIDE_RIGHT, int(max(12, sr.width() - 10)))
                painter.drawText(bot_r, ALIGN_CENTER, elided_sub)
            elif sr.width() >= 20:
                painter.drawText(sr, ALIGN_CENTER, prim[:4])

        # Outer crisp border
        painter.setBrush(BRUSH_NONE)
        painter.setPen(QtGui.QPen(QtGui.QColor(BORDER_INK), 1.2, PEN_SOLID))
        painter.drawRect(bar_rect)

        # Tiny legend strip underneath
        ly = bar_rect.bottom() + 14.0
        f_leg = painter.font()
        f_leg.setPointSize(8)
        f_leg.setBold(False)
        painter.setFont(f_leg)
        lx = 2.0
        if is_managed and self._managed is not None:
            fs_lbl = self._managed.ventoy_fs or "未知"
            legend_items = [
                (BG_VENTOY_TINT, ACCENT_VENTOY, f"Ventoy 主区 ({fs_lbl})", False, False),
                (BORDER_INK, BORDER_INK, "VTOYEFI (32M)", False, False),
                (BG_MUTED, BORDER_INK, "独立分区 (FAT32 ESP)", False, False),
                (BG_CARD, BORDER_INK, "双区原盘直写 (>4GB)", True, False),
                (BG_CARD, TEXT_MUTED, "未分配空位", False, True),
            ]
        else:
            legend_items = [
                (BG_VENTOY_TINT, ACCENT_VENTOY, "Ventoy 主区 (NTFS)", False, False),
                (BORDER_INK, BORDER_INK, "VTOYEFI (32M)", False, False),
                (BG_MUTED, BORDER_INK, "独立分区 (FAT32 ESP)", False, False),
                (BG_CARD, BORDER_INK, "双区原盘直写 (>4GB)", True, False),
            ]
        for fill, border, label, hatch, dashed in legend_items:
            sw = QtCore.QRectF(lx, ly - 8, 10, 10)
            painter.setBrush(QtGui.QBrush(QtGui.QColor(fill), BRUSH_SOLID))
            painter.setPen(QtGui.QPen(QtGui.QColor(border), 1.0, PEN_DASH if dashed else PEN_SOLID))
            painter.drawRect(sw)
            if hatch:
                self._draw_diagonal_hatch(painter, sw, QtGui.QColor("#A1A1AA"))
            painter.setPen(QtGui.QColor(TEXT_SECONDARY))
            painter.drawText(QtCore.QPointF(lx + 15, ly + 1), label)
            lx += 15 + painter.fontMetrics().horizontalAdvance(label) + 18

        painter.end()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event.pos()
        for hit in self._hits:
            if hit.rect.contains(pos.x(), pos.y()):
                QtWidgets.QToolTip.showText(event.globalPos() if hasattr(event, "globalPos") else event.globalPosition().toPoint(), hit.detail, self)
                self.setCursor(CURSOR_POINTING_HAND if hit.part is not None else CURSOR_ARROW)
                return
        self.setCursor(CURSOR_ARROW)
        QtWidgets.QToolTip.hideText()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() != EVENT_MOD_LEFT:
            return
        pos = event.pos()
        for hit in self._hits:
            if hit.part is not None and hit.part.source_image is not None and hit.rect.contains(pos.x(), pos.y()):
                iso = hit.part.source_image
                cur_name = iso.custom_label or hit.part.name
                new_name, ok = QtWidgets.QInputDialog.getText(
                    self,
                    "重命名独立分区",
                    "输入 GPT 分区标识（开机 F2/F12 启动菜单显示，最多 36 字符）：",
                    text=cur_name,
                )
                if ok and new_name.strip():
                    self.tailLabelRenamed.emit(iso, new_name.strip()[:36])
                return
