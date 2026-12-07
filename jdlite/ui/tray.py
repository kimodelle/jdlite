"""System tray icon with the quick actions JDownloader users expect."""
from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QMenu, QSystemTrayIcon

from ..icons import app_icon, icon
from ..net import format_speed


class Tray(QSystemTrayIcon):
    showRequested = pyqtSignal()
    startRequested = pyqtSignal()
    pauseRequested = pyqtSignal()
    settingsRequested = pyqtSignal()
    clipboardToggled = pyqtSignal(bool)
    quitRequested = pyqtSignal()

    def __init__(self, colors: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.colors = colors
        self.setIcon(app_icon())
        self.setToolTip("JDLite")

        menu = QMenu()
        self.act_show = QAction("Show window", menu)
        self.act_show.triggered.connect(self.showRequested.emit)
        menu.addAction(self.act_show)
        menu.addSeparator()

        self.act_start = QAction(icon("start", colors["text"], 32), "Start downloads", menu)
        self.act_start.triggered.connect(self.startRequested.emit)
        self.act_pause = QAction(icon("pause", colors["text"], 32), "Pause downloads", menu)
        self.act_pause.triggered.connect(self.pauseRequested.emit)
        menu.addAction(self.act_start)
        menu.addAction(self.act_pause)
        menu.addSeparator()

        self.act_clipboard = QAction(icon("clipboard", colors["text"], 32),
                                     "Clipboard monitor", menu)
        self.act_clipboard.setCheckable(True)
        self.act_clipboard.setChecked(True)
        self.act_clipboard.toggled.connect(self.clipboardToggled.emit)
        menu.addAction(self.act_clipboard)

        self.act_settings = QAction(icon("settings", colors["text"], 32), "Settings…", menu)
        self.act_settings.triggered.connect(self.settingsRequested.emit)
        menu.addAction(self.act_settings)
        menu.addSeparator()

        self.act_quit = QAction("Quit JDLite", menu)
        self.act_quit.triggered.connect(self.quitRequested.emit)
        menu.addAction(self.act_quit)

        self.setContextMenu(menu)
        self.activated.connect(self._activated)

    def _activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.showRequested.emit()

    def set_clipboard(self, enabled: bool) -> None:
        self.act_clipboard.blockSignals(True)
        self.act_clipboard.setChecked(enabled)
        self.act_clipboard.blockSignals(False)

    def update_status(self, speed: float, active: int, pending: int) -> None:
        if active:
            self.setToolTip(f"JDLite — {active} active, {pending} pending\n{format_speed(speed)}")
        elif pending:
            self.setToolTip(f"JDLite — {pending} pending")
        else:
            self.setToolTip("JDLite — idle")

    def notify(self, title: str, message: str) -> None:
        if self.supportsMessages():
            self.showMessage(title, message, app_icon(), 6000)


__all__ = ["Tray"]
