"""Permanent LinkGrabber filter manager."""
from __future__ import annotations

import re

from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..linkfilter import GrabFilter


class FilterEditDialog(QDialog):
    def __init__(self, rule: GrabFilter, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("LinkGrabber filter")
        self.resize(520, 220)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.enabled = QCheckBox("Enabled")
        self.enabled.setChecked(rule.enabled)
        self.name = QLineEdit(rule.name)
        self.name.setPlaceholderText("e.g. Hide text files")
        self.pattern = QLineEdit(rule.pattern)
        self.pattern.setPlaceholderText(r"e.g. \.txt$")
        self.regex = QCheckBox("Regular expression")
        self.regex.setChecked(rule.regex)
        form.addRow(self.enabled)
        form.addRow("Name", self.name)
        form.addRow("Pattern", self.pattern)
        form.addRow(self.regex)
        layout.addLayout(form)
        note = QLabel(
            "Matching links are hidden from the LinkGrabber permanently. "
            "Use <b>Show filtered</b> in the LinkGrabber to inspect and "
            "restore them."
        )
        note.setWordWrap(True)
        note.setProperty("dim", True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self) -> None:
        pattern = self.pattern.text().strip()
        if not pattern:
            QMessageBox.warning(self, "LinkGrabber filter", "A pattern is required.")
            return
        if self.regex.isChecked():
            try:
                re.compile(pattern)
            except re.error as exc:
                QMessageBox.warning(self, "LinkGrabber filter",
                                    f"The pattern is not valid: {exc}")
                return
        super().accept()

    def rule(self) -> GrabFilter:
        return GrabFilter(
            enabled=self.enabled.isChecked(),
            name=self.name.text().strip() or "Filter",
            pattern=self.pattern.text().strip(),
            regex=self.regex.isChecked(),
        )


class FiltersDialog(QDialog):
    def __init__(self, filters: list[dict], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("LinkGrabber filters")
        self.resize(720, 400)
        self._filters = [GrabFilter.from_dict(item) for item in filters
                         if isinstance(item, dict)]

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Filters run on every LinkGrabber rebuild and hide matching links "
            "until you use <b>Show filtered</b>. They are separate from the "
            "named views, which only change what the current list shows."
        )
        intro.setWordWrap(True)
        intro.setProperty("dim", True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["On", "Name", "Pattern", "Regex"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.doubleClicked.connect(lambda *_: self.edit_selected())
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)

        row = QHBoxLayout()
        add = QPushButton("Add…")
        add.clicked.connect(self.add_filter)
        edit = QPushButton("Edit…")
        edit.clicked.connect(self.edit_selected)
        remove = QPushButton("Remove")
        remove.clicked.connect(self.remove_selected)
        for button in (add, edit, remove):
            row.addWidget(button)
        row.addStretch(1)
        layout.addLayout(row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh()

    def _refresh(self) -> None:
        self.table.setRowCount(len(self._filters))
        for row, rule in enumerate(self._filters):
            values = ["yes" if rule.enabled else "", rule.name, rule.pattern,
                      "yes" if rule.regex else ""]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 2:
                    item.setToolTip(value)
                self.table.setItem(row, column, item)

    def _selected_index(self) -> int:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return rows[0].row() if rows else -1

    def add_filter(self) -> None:
        dialog = FilterEditDialog(GrabFilter(name=f"Filter {len(self._filters) + 1}"), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._filters.append(dialog.rule())
            self._refresh()
            self.table.selectRow(len(self._filters) - 1)

    def edit_selected(self) -> None:
        index = self._selected_index()
        if index < 0 or index >= len(self._filters):
            return
        dialog = FilterEditDialog(self._filters[index], self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._filters[index] = dialog.rule()
            self._refresh()
            self.table.selectRow(index)

    def remove_selected(self) -> None:
        index = self._selected_index()
        if index < 0 or index >= len(self._filters):
            return
        if QMessageBox.question(self, "Remove filter",
                                f"Remove “{self._filters[index].name}”?") \
                == QMessageBox.StandardButton.Yes:
            self._filters.pop(index)
            self._refresh()
            if self._filters:
                self.table.selectRow(min(index, len(self._filters) - 1))

    def filters(self) -> list[dict]:
        return [rule.to_dict() for rule in self._filters]


__all__ = ["FilterEditDialog", "FiltersDialog"]
