"""The log dock: filterable, colour coded application log."""
from __future__ import annotations

import html
import time

from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

LEVEL_ORDER = {"debug": 0, "info": 1, "warning": 2, "error": 3}


class LogView(QWidget):
    def __init__(self, colors: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.colors = colors
        self._lines: list[tuple[str, str, str]] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        bar = QHBoxLayout()
        bar.setContentsMargins(6, 4, 6, 4)
        bar.addWidget(QLabel("Show:"))
        self.filter = QComboBox()
        self.filter.addItems(["All", "Info", "Warnings", "Errors"])
        self.filter.currentIndexChanged.connect(self._rerender)
        bar.addWidget(self.filter)
        bar.addStretch(1)
        clear = QPushButton("Clear")
        clear.setProperty("flat", True)
        clear.clicked.connect(self.clear)
        bar.addWidget(clear)
        layout.addLayout(bar)

        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setMaximumBlockCount(5000)
        font = QFont("JetBrains Mono")
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.text.setFont(font)
        layout.addWidget(self.text, 1)

        self._style()

    def _style(self) -> None:
        self.text.setStyleSheet(
            f"QPlainTextEdit {{ background: {self.colors['base']};"
            f" border: none; padding: 4px; color: {self.colors['text']}; }}"
        )

    def set_colors(self, colors: dict[str, str]) -> None:
        self.colors = colors
        self._style()
        self._rerender()

    def append(self, level: str, message: str) -> None:
        level = (level or "info").lower()
        stamp = time.strftime("%H:%M:%S")
        self._lines.append((level, stamp, message))
        if len(self._lines) > 5000:
            self._lines = self._lines[-5000:]
        if self._passes(level):
            self.text.appendHtml(self._format(level, stamp, message))

    def _passes(self, level: str) -> bool:
        choice = self.filter.currentIndex()
        if choice == 0:
            return True
        if choice == 1:
            return level in ("info",)
        if choice == 2:
            return level in ("warning",)
        return level in ("error",)

    def _format(self, level: str, stamp: str, message: str) -> str:
        colors = self.colors
        color = {
            "error": colors["negative"],
            "warning": colors["warning"],
            "debug": colors["dim"],
        }.get(level, colors["text"])
        safe = html.escape(message).replace("\n", "<br>")
        return (f'<span style="color:{colors["dim"]}">{stamp}</span> '
                f'<span style="color:{color}">{safe}</span>')

    def _rerender(self) -> None:
        self.text.clear()
        for level, stamp, message in self._lines[-1500:]:
            if self._passes(level):
                self.text.appendHtml(self._format(level, stamp, message))
        scrollbar = self.text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def clear(self) -> None:
        self._lines.clear()
        self.text.clear()


__all__ = ["LEVEL_ORDER", "LogView"]
