"""Scheduler dialog: timed start/stop/speed-limit actions."""
from __future__ import annotations

from PyQt6.QtCore import QTime, Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTimeEdit,
    QVBoxLayout,
)

from ..scheduler import ACTIONS, DAYS, Scheduler, ScheduleStore, Task


class SchedulerDialog(QDialog):
    def __init__(self, scheduler: Scheduler, parent=None) -> None:
        super().__init__(parent)
        self.scheduler = scheduler
        self.store = scheduler.store
        self.setWindowTitle("Scheduler")
        self.resize(680, 400)

        layout = QVBoxLayout(self)
        intro = QLabel("Run an action at a fixed time, like JDownloader's scheduler.")
        intro.setProperty("dim", True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Enabled", "Time", "Days", "Action"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

        row = QHBoxLayout()
        add = QPushButton("Add")
        add.clicked.connect(lambda: self._add_task(Task()))
        remove = QPushButton("Remove")
        remove.clicked.connect(self._remove_selected)
        row.addWidget(add)
        row.addWidget(remove)
        row.addStretch(1)
        layout.addLayout(row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        for task in self.store.tasks:
            self._add_task(task)

    def _add_task(self, task: Task) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)

        enabled = QComboBox()
        enabled.addItems(["Enabled", "Disabled"])
        enabled.setCurrentIndex(0 if task.enabled else 1)
        self.table.setCellWidget(row, 0, enabled)

        time_edit = QTimeEdit()
        time_edit.setDisplayFormat("HH:mm")
        hours, _, minutes = task.time.partition(":")
        try:
            time_edit.setTime(QTime(int(hours or 0), int(minutes or 0)))
        except ValueError:
            time_edit.setTime(QTime(3, 0))
        self.table.setCellWidget(row, 1, time_edit)

        days = QComboBox()
        for key, label in DAYS.items():
            days.addItem(label, key)
        index = days.findData(task.days)
        days.setCurrentIndex(max(0, index))
        self.table.setCellWidget(row, 2, days)

        action = QComboBox()
        for key, label in ACTIONS.items():
            action.addItem(label, key)
        index = action.findData(task.action)
        action.setCurrentIndex(max(0, index))
        self.table.setCellWidget(row, 3, action)

    def _remove_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return
        for index in sorted((item.row() for item in rows), reverse=True):
            self.table.removeRow(index)

    def _tasks(self) -> list[Task]:
        tasks: list[Task] = []
        for row in range(self.table.rowCount()):
            enabled = self.table.cellWidget(row, 0)
            time_edit = self.table.cellWidget(row, 1)
            days = self.table.cellWidget(row, 2)
            action = self.table.cellWidget(row, 3)
            if not isinstance(days, QComboBox) or not isinstance(action, QComboBox):
                continue
            tasks.append(Task(
                action=str(action.currentData()),
                time=time_edit.time().toString("HH:mm") if isinstance(time_edit, QTimeEdit) else "03:00",
                days=str(days.currentData()),
                enabled=isinstance(enabled, QComboBox) and enabled.currentIndex() == 0,
            ))
        return tasks

    def accept(self) -> None:
        self.scheduler.set_tasks(self._tasks())
        super().accept()


__all__ = ["SchedulerDialog", "ScheduleStore", "Qt"]
