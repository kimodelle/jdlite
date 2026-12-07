"""Small custom widgets: the live speed graph and a few shared painters."""
from __future__ import annotations

from PyQt6.QtCore import QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QSizePolicy, QWidget

from ..net import format_speed


class SpeedGraph(QWidget):
    """A live sparkline of the total download speed."""

    def __init__(self, stats, colors: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.stats = stats
        self.colors = colors
        self.points: list[float] | None = None
        self.setMinimumSize(110, 24)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def set_colors(self, colors: dict[str, str]) -> None:
        self.colors = colors
        self.update()

    def set_points(self, points: list[float] | None) -> None:
        self.points = points
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(220, 30)

    def paintEvent(self, event) -> None:  # noqa: N802
        colors = self.colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(colors["base"]))
        painter.drawRoundedRect(rect, 4, 4)
        painter.setPen(QPen(QColor(colors["border"]), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 4, 4)

        data = list(self.points if self.points is not None else self.stats.series())[-240:]
        if len(data) < 2:
            painter.setPen(QColor(colors["dim"]))
            font = QFont(painter.font())
            font.setPointSizeF(max(7.0, font.pointSizeF() - 2))
            painter.setFont(font)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "No traffic yet")
            return

        peak = max(max(data), 1.0)
        inner = rect.adjusted(3, 3, -3, -3)
        step = inner.width() / max(1, len(data) - 1)
        path = QPainterPath()
        path.moveTo(inner.left(), inner.bottom())
        for index, value in enumerate(data):
            x = inner.left() + index * step
            y = inner.bottom() - (value / peak) * inner.height()
            path.lineTo(x, y)
        path.lineTo(inner.right(), inner.bottom())
        path.closeSubpath()

        gradient = QLinearGradient(0, inner.top(), 0, inner.bottom())
        accent = QColor(colors["accent"])
        top = QColor(accent)
        top.setAlpha(120)
        bottom = QColor(accent)
        bottom.setAlpha(10)
        gradient.setColorAt(0.0, top)
        gradient.setColorAt(1.0, bottom)
        painter.fillPath(path, gradient)

        line = QPainterPath()
        for index, value in enumerate(data):
            x = inner.left() + index * step
            y = inner.bottom() - (value / peak) * inner.height()
            if index == 0:
                line.moveTo(x, y)
            else:
                line.lineTo(x, y)
        painter.setPen(QPen(accent, 1.6))
        painter.drawPath(line)


class InfoLabel(QWidget):
    """Two-line label used in the details strip (caption + value)."""

    def __init__(self, caption: str, value: str = "\u2014", parent: QWidget | None = None):
        super().__init__(parent)
        from PyQt6.QtWidgets import QLabel, QVBoxLayout

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(1)
        self.caption = QLabel(caption)
        self.caption.setProperty("dim", True)
        font = self.caption.font()
        font.setPointSizeF(max(7.5, font.pointSizeF() - 1.5))
        self.caption.setFont(font)
        self.value = QLabel(value)
        self.value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.caption)
        layout.addWidget(self.value)

    def set_value(self, text: str) -> None:
        self.value.setText(text or "\u2014")


def human_progress(progress: float | None, size: int | None = None) -> str:
    if progress is None:
        return ""
    percent = progress * 100
    if percent >= 100:
        return "100%"
    if percent >= 10:
        return f"{percent:.0f}%"
    return f"{percent:.1f}%"


__all__ = ["InfoLabel", "SpeedGraph", "format_speed", "human_progress"]
