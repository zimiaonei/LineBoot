from __future__ import annotations

from lineboot.ui.qt_compat import (
    ANTIALIAS,
    BRUSH_NONE,
    BRUSH_SOLID,
    CAP_ROUND,
    IMAGE_FORMAT_ARGB32,
    JOIN_ROUND,
    QtCore,
    QtGui,
)


def make_line_icon(name: str, size: int = 16, color: str = "#111111") -> QtGui.QIcon:
    """Draw a crisp 1.5px architectural line-art vector icon at 2x DPI."""
    scale = 2
    px = size * scale
    pm = QtGui.QPixmap(px, px)
    pm.fill(QtGui.QColor(0, 0, 0, 0))

    painter = QtGui.QPainter(pm)
    painter.setRenderHint(ANTIALIAS, True)
    pen = QtGui.QPen(QtGui.QColor(color))
    pen.setWidthF(1.6 * scale)
    pen.setCapStyle(CAP_ROUND)
    pen.setJoinStyle(JOIN_ROUND)
    painter.setPen(pen)
    painter.setBrush(BRUSH_NONE)

    s = float(px)

    def p(x: float, y: float) -> QtCore.QPointF:
        return QtCore.QPointF(x * s / 16.0, y * s / 16.0)

    def r(x: float, y: float, w: float, h: float) -> QtCore.QRectF:
        return QtCore.QRectF(x * s / 16.0, y * s / 16.0, w * s / 16.0, h * s / 16.0)

    if name == "logo":
        painter.drawRoundedRect(r(2, 3, 12, 10), 2 * scale, 2 * scale)
        painter.drawLine(p(8, 3), p(8, 13))
        painter.drawLine(p(11, 3), p(11, 13))
        painter.drawLine(p(4.5, 8), p(5.5, 8))
    elif name == "usb":
        painter.drawRoundedRect(r(4, 6, 8, 8), 1.5 * scale, 1.5 * scale)
        painter.drawLine(p(5.5, 6), p(5.5, 2.5))
        painter.drawLine(p(10.5, 6), p(10.5, 2.5))
        painter.drawLine(p(5.5, 2.5), p(10.5, 2.5))
        painter.drawLine(p(8, 9.5), p(8, 11.5))
    elif name == "disc":
        painter.drawEllipse(r(2, 2, 12, 12))
        painter.drawEllipse(r(6, 6, 4, 4))
    elif name == "clone":
        painter.drawRoundedRect(r(2, 2, 8, 8), 1.2 * scale, 1.2 * scale)
        painter.drawRoundedRect(r(6, 6, 8, 8), 1.2 * scale, 1.2 * scale)
    elif name == "folder":
        path = QtGui.QPainterPath()
        path.moveTo(p(2, 4.5))
        path.lineTo(p(6, 4.5))
        path.lineTo(p(7.5, 6))
        path.lineTo(p(14, 6))
        path.lineTo(p(14, 13))
        path.lineTo(p(2, 13))
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "warning":
        path = QtGui.QPainterPath()
        path.moveTo(p(8, 2.2))
        path.lineTo(p(14, 13.5))
        path.lineTo(p(2, 13.5))
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawLine(p(8, 6.5), p(8, 9.5))
        painter.drawPoint(p(8, 11.5))
    elif name == "check":
        painter.drawLine(p(3, 8.5), p(6.5, 12))
        painter.drawLine(p(6.5, 12), p(13, 4.5))
    elif name == "refresh":
        painter.drawArc(r(2.5, 2.5, 11, 11), 40 * 16, 280 * 16)
        painter.drawLine(p(12.2, 2.5), p(12.2, 6))
        painter.drawLine(p(12.2, 6), p(8.8, 6))
    elif name == "settings":
        painter.drawEllipse(r(5.5, 5.5, 5, 5))
        for dx, dy in [(0, -5), (0, 5), (-5, 0), (5, 0), (-3.5, -3.5), (3.5, -3.5), (-3.5, 3.5), (3.5, 3.5)]:
            painter.drawLine(p(8 + dx * 0.65, 8 + dy * 0.65), p(8 + dx, 8 + dy))
    elif name == "plus":
        painter.drawLine(p(8, 3), p(8, 13))
        painter.drawLine(p(3, 8), p(13, 8))
    elif name == "close":
        painter.drawLine(p(4, 4), p(12, 12))
        painter.drawLine(p(12, 4), p(4, 12))
    elif name == "lock":
        painter.drawRoundedRect(r(3.5, 7.5, 9, 6.5), 1.2 * scale, 1.2 * scale)
        painter.drawArc(r(5, 3, 6, 6), 0, 180 * 16)
        painter.drawLine(p(5, 6), p(5, 7.5))
        painter.drawLine(p(11, 6), p(11, 7.5))
    elif name == "shield":
        path = QtGui.QPainterPath()
        path.moveTo(p(8, 2))
        path.lineTo(p(13.5, 4.2))
        path.lineTo(p(13.5, 8.2))
        path.cubicTo(p(13.5, 11.4), p(11.1, 13.4), p(8, 14.5))
        path.cubicTo(p(4.9, 13.4), p(2.5, 11.4), p(2.5, 8.2))
        path.lineTo(p(2.5, 4.2))
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "chevron_right":
        painter.drawLine(p(6, 3.5), p(10.5, 8))
        painter.drawLine(p(10.5, 8), p(6, 12.5))
    elif name == "chevron_down":
        painter.drawLine(p(3.5, 6), p(8, 10.5))
        painter.drawLine(p(8, 10.5), p(12.5, 6))
    elif name == "swap":
        painter.drawLine(p(3, 6), p(13, 6))
        painter.drawLine(p(10, 3.5), p(13, 6))
        painter.drawLine(p(13, 10), p(3, 10))
        painter.drawLine(p(6, 12.5), p(3, 10))

    painter.end()
    pm.setDevicePixelRatio(float(scale))
    return QtGui.QIcon(pm)


def render_app_icon_image(size: int) -> QtGui.QImage:
    """Render the LineBoot app icon tile as a transparent square ARGB32 QImage."""
    if size <= 0:
        raise ValueError(f"Icon size must be positive: {size}")
    img = QtGui.QImage(size, size, IMAGE_FORMAT_ARGB32)
    img.fill(QtGui.QColor(0, 0, 0, 0))

    painter = QtGui.QPainter(img)
    painter.setRenderHint(ANTIALIAS, True)

    s = float(size)
    # Outer white rounded-square tile with crisp hairline border for light & dark surfaces
    margin = s * 0.0625
    tile_border = max(1.0, s / 32.0)
    tile_rect = QtCore.QRectF(margin, margin, s - 2.0 * margin, s - 2.0 * margin)
    tile_pen = QtGui.QPen(QtGui.QColor("#D4D4D8"))
    tile_pen.setWidthF(tile_border)
    painter.setPen(tile_pen)
    painter.setBrush(QtGui.QBrush(QtGui.QColor("#FFFFFF"), BRUSH_SOLID))
    tile_rad = s * 0.20
    painter.drawRoundedRect(tile_rect, tile_rad, tile_rad)

    # Centered LineBoot partition line-art mark faithful to make_line_icon("logo")
    stroke = max(1.3, s * 0.082)
    mark_pen = QtGui.QPen(QtGui.QColor("#111111"))
    mark_pen.setWidthF(stroke)
    mark_pen.setCapStyle(CAP_ROUND)
    mark_pen.setJoinStyle(JOIN_ROUND)
    painter.setPen(mark_pen)
    painter.setBrush(BRUSH_NONE)

    mark_rect = QtCore.QRectF(s * 0.195, s * 0.265, s * 0.610, s * 0.470)
    mark_rad = s * 0.10
    painter.drawRoundedRect(mark_rect, mark_rad, mark_rad)
    painter.drawLine(QtCore.QPointF(s * 0.500, s * 0.265), QtCore.QPointF(s * 0.500, s * 0.735))
    painter.drawLine(QtCore.QPointF(s * 0.655, s * 0.265), QtCore.QPointF(s * 0.655, s * 0.735))
    painter.drawLine(QtCore.QPointF(s * 0.315, s * 0.500), QtCore.QPointF(s * 0.385, s * 0.500))

    painter.end()
    return img


def make_app_icon() -> QtGui.QIcon:
    """Build a multi-resolution QIcon for window titlebars, taskbars, and docks."""
    icon = QtGui.QIcon()
    for sz in (16, 24, 32, 48, 64, 128, 256):
        icon.addPixmap(QtGui.QPixmap.fromImage(render_app_icon_image(sz)))
    return icon
