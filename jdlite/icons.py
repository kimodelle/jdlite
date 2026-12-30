"""Vector icons drawn with QPainter so the app ships no external image files."""
from __future__ import annotations

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QPolygonF,
)

_CACHE: dict[tuple[str, str, int], QIcon] = {}


def _default_color() -> str:
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is not None:
        try:
            return app.palette().color(QPalette.ColorRole.ButtonText).name()
        except Exception:
            pass
    return "#eff0f1"


def _pen(painter: QPainter, color: QColor, width: float = 5.0) -> None:
    pen = QPen(color, width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)


def _draw(name: str, painter: QPainter, color: QColor) -> None:
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if name in ("download", "tray"):
        _pen(painter, color, 5.5)
        painter.drawLine(QPointF(32, 12), QPointF(32, 38))
        painter.drawPolyline(QPolygonF([QPointF(20, 28), QPointF(32, 42), QPointF(44, 28)]))
        painter.drawLine(QPointF(14, 50), QPointF(50, 50))
    elif name == "add":
        _pen(painter, color, 5.5)
        painter.drawLine(QPointF(32, 14), QPointF(32, 50))
        painter.drawLine(QPointF(14, 32), QPointF(50, 32))
    elif name == "start":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawPolygon(QPolygonF([QPointF(24, 14), QPointF(24, 50), QPointF(50, 32)]))
    elif name == "pause":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(QRectF(21, 15, 8, 34), 3, 3)
        painter.drawRoundedRect(QRectF(35, 15, 8, 34), 3, 3)
    elif name == "stop":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(QRectF(17, 17, 30, 30), 4, 4)
    elif name == "remove":
        _pen(painter, color, 4.5)
        painter.drawLine(QPointF(16, 21), QPointF(48, 21))
        painter.drawLine(QPointF(27, 13), QPointF(37, 13))
        painter.drawLine(QPointF(27, 13), QPointF(27, 19))
        painter.drawLine(QPointF(37, 13), QPointF(37, 19))
        path = QPainterPath(QPointF(21, 21))
        path.lineTo(23.5, 50)
        path.lineTo(40.5, 50)
        path.lineTo(43, 21)
        painter.drawPath(path)
        painter.drawLine(QPointF(29, 29), QPointF(30, 43))
        painter.drawLine(QPointF(36, 29), QPointF(35, 43))
    elif name == "settings":
        _pen(painter, color, 4.5)
        painter.drawEllipse(QPointF(32, 32), 8.5, 8.5)
        painter.drawEllipse(QPointF(32, 32), 14.5, 14.5)
        for index in range(8):
            painter.save()
            painter.translate(32, 32)
            painter.rotate(index * 45)
            painter.drawLine(QPointF(0, -17), QPointF(0, -22))
            painter.restore()
    elif name == "folder":
        _pen(painter, color, 4.5)
        path = QPainterPath(QPointF(12, 21))
        path.lineTo(25, 21)
        path.lineTo(30, 27)
        path.lineTo(52, 27)
        path.lineTo(52, 48)
        path.lineTo(12, 48)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "clipboard":
        _pen(painter, color, 4.5)
        painter.drawRoundedRect(QRectF(17, 15, 30, 38), 4, 4)
        painter.drawRoundedRect(QRectF(25, 10, 14, 9), 3, 3)
        painter.drawLine(QPointF(24, 31), QPointF(40, 31))
        painter.drawLine(QPointF(24, 40), QPointF(36, 40))
    elif name == "account":
        _pen(painter, color, 4.5)
        painter.drawEllipse(QPointF(32, 23), 9, 9)
        path = QPainterPath(QPointF(14, 52))
        path.cubicTo(QPointF(15, 37), QPointF(49, 37), QPointF(50, 52))
        painter.drawPath(path)
    elif name == "schedule":
        _pen(painter, color, 4.5)
        painter.drawEllipse(QPointF(32, 32), 18, 18)
        painter.drawLine(QPointF(32, 32), QPointF(32, 20))
        painter.drawLine(QPointF(32, 32), QPointF(42, 37))
    elif name == "threads":
        _pen(painter, color, 4.0)
        for x in (20.0, 32.0, 44.0):
            painter.drawLine(QPointF(x, 13), QPointF(x, 48))
            painter.drawPolyline(QPolygonF([
                QPointF(x - 6, 42), QPointF(x, 49), QPointF(x + 6, 42),
            ]))
    elif name == "speed":
        _pen(painter, color, 4.5)
        painter.drawArc(QRectF(12, 16, 40, 40), 0, 180 * 16)
        painter.drawLine(QPointF(32, 36), QPointF(44, 24))
        painter.setBrush(color)
        painter.drawEllipse(QPointF(32, 36), 3, 3)
    elif name == "graph":
        _pen(painter, color, 4.5)
        painter.drawPolyline(QPolygonF([
            QPointF(12, 46), QPointF(23, 32), QPointF(33, 38), QPointF(44, 20), QPointF(52, 26),
        ]))
    elif name == "link":
        _pen(painter, color, 4.5)
        painter.save()
        painter.translate(32, 32)
        painter.rotate(-45)
        painter.drawRoundedRect(QRectF(-21, -8, 22, 16), 8, 8)
        painter.drawRoundedRect(QRectF(-1, -8, 22, 16), 8, 8)
        painter.restore()
    elif name == "check":
        _pen(painter, color, 6.0)
        painter.drawPolyline(QPolygonF([QPointF(14, 33), QPointF(27, 46), QPointF(50, 18)]))
    elif name == "error":
        _pen(painter, color, 4.5)
        painter.drawEllipse(QPointF(32, 32), 19, 19)
        painter.drawLine(QPointF(32, 20), QPointF(32, 36))
        painter.setBrush(color)
        painter.drawEllipse(QPointF(32, 44), 2.6, 2.6)
    elif name == "search":
        _pen(painter, color, 5.0)
        painter.drawEllipse(QPointF(28, 28), 13, 13)
        painter.drawLine(QPointF(38, 38), QPointF(50, 50))
    elif name == "clean":
        _pen(painter, color, 4.5)
        painter.drawLine(QPointF(20, 44), QPointF(38, 26))
        painter.drawLine(QPointF(26, 50), QPointF(44, 32))
        painter.drawLine(QPointF(38, 26), QPointF(44, 32))
        painter.drawLine(QPointF(20, 44), QPointF(26, 50))
        painter.drawLine(QPointF(44, 18), QPointF(50, 12))
        painter.drawLine(QPointF(46, 14), QPointF(52, 20))
    elif name == "move":
        _pen(painter, color, 5.0)
        painter.drawLine(QPointF(12, 32), QPointF(46, 32))
        painter.drawPolyline(QPolygonF([QPointF(34, 20), QPointF(46, 32), QPointF(34, 44)]))
    elif name == "open":
        _pen(painter, color, 4.5)
        painter.drawPolyline(QPolygonF([
            QPointF(26, 16), QPointF(14, 16), QPointF(14, 50), QPointF(48, 50), QPointF(48, 38),
        ]))
        painter.drawLine(QPointF(30, 34), QPointF(50, 14))
        painter.drawPolyline(QPolygonF([
            QPointF(36, 14), QPointF(50, 14), QPointF(50, 28),
        ]))
    elif name == "archive":
        _pen(painter, color, 4.5)
        painter.drawRoundedRect(QRectF(13, 22, 38, 28), 3, 3)
        painter.drawLine(QPointF(13, 32), QPointF(51, 32))
        painter.drawRect(QRectF(27, 15, 10, 7))
    elif name == "edit":
        _pen(painter, color, 4.5)
        painter.drawLine(QPointF(18, 44), QPointF(42, 20))
        painter.drawLine(QPointF(40, 14), QPointF(50, 24))
        painter.drawLine(QPointF(16, 46), QPointF(20, 36))
        painter.drawLine(QPointF(20, 36), QPointF(28, 44))
    elif name == "captcha":
        # A shield with a check: browser verification, not a solved captcha.
        _pen(painter, color, 4.5)
        path = QPainterPath(QPointF(32, 12))
        path.lineTo(50, 19)
        path.lineTo(50, 33)
        path.cubicTo(QPointF(50, 45), QPointF(42, 51), QPointF(32, 54))
        path.cubicTo(QPointF(22, 51), QPointF(14, 45), QPointF(14, 33))
        path.lineTo(14, 19)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawPolyline(QPolygonF([
            QPointF(23, 33), QPointF(30, 40), QPointF(42, 26),
        ]))
    elif name == "info":
        _pen(painter, color, 4.5)
        painter.drawEllipse(QPointF(32, 32), 19, 19)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(32, 21), 2.6, 2.6)
        painter.drawLine(QPointF(32, 30), QPointF(32, 44))
    elif name == "refresh":
        _pen(painter, color, 4.5)
        painter.drawArc(QRectF(14, 14, 36, 36), 40 * 16, 280 * 16)
        painter.drawPolyline(QPolygonF([
            QPointF(44, 8), QPointF(48, 22), QPointF(34, 20),
        ]))
    else:  # fallback: a dot, never an empty icon
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(32, 32), 16, 16)


def pixmap(name: str, color: str | None = None, size: int = 64) -> QPixmap:
    color = color or _default_color()
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(size / 64.0, size / 64.0)
    try:
        _draw(name, painter, QColor(color))
    finally:
        painter.end()
    return pix


def icon(name: str, color: str | None = None, size: int = 64) -> QIcon:
    key = (name, color or "", size)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    result = QIcon(pixmap(name, color, size))
    _CACHE[key] = result
    return result


def app_icon(color: str = "#3daee9") -> QIcon:
    """The window/tray icon: a download arrow on a dark rounded tile."""
    result = QIcon()
    for size in (16, 22, 24, 32, 48, 64, 128, 256):
        pix = QPixmap(size, size)
        pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size / 64.0, size / 64.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#1b1e21"))
        painter.drawRoundedRect(QRectF(1, 1, 62, 62), 13, 13)
        _draw("download", painter, QColor(color))
        painter.end()
        result.addPixmap(pix)
    return result


def clear_cache() -> None:
    _CACHE.clear()


__all__ = ["app_icon", "clear_cache", "icon", "pixmap"]
