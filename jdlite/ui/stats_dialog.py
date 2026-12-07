"""Session statistics: totals, speed history and per-host traffic."""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..net import format_size, format_speed
from ..stats import StatsTracker
from .widgets import SpeedGraph


class StatCard(QLabel):
    def __init__(self, caption: str, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("role", "card")
        self.setWordWrap(True)
        self.setMinimumHeight(56)
        self.setText(caption)

    def set(self, caption: str, value: str) -> None:
        self.setText(f'<span style="font-size:11px;">{caption}</span><br>'
                     f'<span style="font-size:19px; font-weight:600;">{value}</span>')


class StatsDialog(QDialog):
    def __init__(self, stats: StatsTracker, colors: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.stats = stats
        self.setWindowTitle("Statistics")
        self.resize(720, 520)
        layout = QVBoxLayout(self)

        grid = QGridLayout()
        grid.setSpacing(8)
        self.card_downloaded = StatCard("")
        self.card_files = StatCard("")
        self.card_peak = StatCard("")
        self.card_average = StatCard("")
        grid.addWidget(self.card_downloaded, 0, 0)
        grid.addWidget(self.card_files, 0, 1)
        grid.addWidget(self.card_peak, 0, 2)
        grid.addWidget(self.card_average, 0, 3)
        layout.addLayout(grid)

        layout.addWidget(QLabel("Download speed (last 5 minutes)"))
        self.graph = SpeedGraph(stats, colors)
        self.graph.setMinimumHeight(140)
        self.graph.set_points(stats.series())
        layout.addWidget(self.graph)

        layout.addWidget(QLabel("Traffic per host"))
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Host", "Downloaded"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons, alignment=Qt.AlignmentFlag.AlignRight)
        self.refresh()

    def refresh(self) -> None:
        session = self.stats.session
        self.card_downloaded.set("Downloaded this session", format_size(session.downloaded))
        self.card_files.set("Files finished", str(session.files))
        self.card_peak.set("Peak speed", format_speed(self.stats.peak))
        self.card_average.set("Average speed", format_speed(self.stats.average()))
        self.graph.set_points(self.stats.series())
        hosts = sorted(session.per_host.items(), key=lambda item: item[1], reverse=True)
        self.table.setRowCount(len(hosts))
        for row, (host, size) in enumerate(hosts):
            self.table.setItem(row, 0, QTableWidgetItem(host))
            item = QTableWidgetItem(format_size(size))
            item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 1, item)


__all__ = ["StatCard", "StatsDialog"]
