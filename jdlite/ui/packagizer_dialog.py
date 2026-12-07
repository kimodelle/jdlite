"""Packagizer rule manager: ordered match/rename/folder/comment rules."""
from __future__ import annotations

import re

from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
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
    QWidget,
)

from ..destinations import folder_error
from ..packagizer import PackagizerRule


class RuleEditDialog(QDialog):
    def __init__(self, rule: PackagizerRule, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Packagizer rule")
        self.resize(620, 430)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(8)

        self.enabled = QCheckBox("Enabled")
        self.enabled.setChecked(rule.enabled)
        self.name = QLineEdit(rule.name)
        self.name.setPlaceholderText("e.g. Rename release archives")
        self.url_pattern = QLineEdit(rule.url_pattern)
        self.url_pattern.setPlaceholderText(r"e.g. example\.com/files/")
        self.filename_pattern = QLineEdit(rule.filename_pattern)
        self.filename_pattern.setPlaceholderText(r"e.g. ^(.+)\.zip$")
        self.rename = QLineEdit(rule.rename)
        self.rename.setPlaceholderText(r"e.g. \1-archive.zip")
        self.package_name = QLineEdit(rule.package_name)
        self.package_name.setPlaceholderText("Optional new package name")
        self.folder = QLineEdit(rule.folder)
        self.folder.setPlaceholderText("Optional folder, absolute or below the download folder")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_folder)
        folder_row = QHBoxLayout()
        folder_row.setContentsMargins(0, 0, 0, 0)
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        folder_holder = QWidget()
        folder_holder.setLayout(folder_row)
        self.comment = QLineEdit(rule.comment)
        self.comment.setPlaceholderText("Optional package comment")
        self.stop = QCheckBox("Stop after this rule")
        self.stop.setChecked(rule.stop)

        form.addRow(self.enabled)
        form.addRow("Name", self.name)
        form.addRow("URL matches", self.url_pattern)
        form.addRow("File name matches", self.filename_pattern)
        form.addRow("Rename to", self.rename)
        form.addRow("Package name", self.package_name)
        form.addRow("Download folder", folder_holder)
        form.addRow("Comment", self.comment)
        form.addRow(self.stop)
        layout.addLayout(form)

        note = QLabel(
            "A rule matches when every non-empty pattern matches. Use Python "
            "regular expressions; <code>\\1</code> refers to the first capture "
            "group. Rename requires a file-name match. The first matching rule "
            "that sets a package name, folder or comment wins those package "
            "values; rename actions run in rule order."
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

    def _browse_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Package download folder",
                                                self.folder.text())
        if path:
            self.folder.setText(path)

    def accept(self) -> None:
        if not self.url_pattern.text().strip() and not self.filename_pattern.text().strip():
            QMessageBox.warning(self, "Packagizer rule",
                                "Set a URL pattern, a file-name pattern, or both.")
            return
        for label, value in (("URL", self.url_pattern.text().strip()),
                             ("file name", self.filename_pattern.text().strip())):
            if not value:
                continue
            try:
                re.compile(value)
            except re.error as exc:
                QMessageBox.warning(self, "Packagizer rule",
                                    f"The {label} pattern is not valid: {exc}")
                return
        if self.rename.text().strip() and not self.filename_pattern.text().strip():
            QMessageBox.warning(self, "Packagizer rule",
                                "A rename needs a file-name pattern to replace.")
            return
        folder = self.folder.text().strip()
        error = folder_error(folder)
        if error:
            QMessageBox.warning(self, "Packagizer rule", error)
            return
        super().accept()

    def rule(self) -> PackagizerRule:
        return PackagizerRule(
            enabled=self.enabled.isChecked(),
            name=self.name.text().strip() or "Rule",
            url_pattern=self.url_pattern.text().strip(),
            filename_pattern=self.filename_pattern.text().strip(),
            rename=self.rename.text(),
            package_name=self.package_name.text().strip(),
            folder=self.folder.text().strip(),
            comment=self.comment.text().strip(),
            stop=self.stop.isChecked(),
        )


class PackagizerDialog(QDialog):
    def __init__(self, rules: list[dict], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Packagizer rules")
        self.resize(1040, 500)
        self._rules = [PackagizerRule.from_dict(rule) for rule in rules
                       if isinstance(rule, dict)]

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Rules run in order when grabbed links are moved to Downloads. "
            "They can rename files, choose the package name, set a package "
            "download folder and add a comment. <b>Stop after this rule</b> "
            "skips the remaining rules for that link."
        )
        intro.setWordWrap(True)
        intro.setProperty("dim", True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels([
            "On", "Name", "URL pattern", "File pattern", "Rename to",
            "Package", "Folder", "Comment", "Stop",
        ])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.doubleClicked.connect(lambda *_: self.edit_selected())
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(7, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(8, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)

        row = QHBoxLayout()
        add = QPushButton("Add…")
        add.clicked.connect(self.add_rule)
        edit = QPushButton("Edit…")
        edit.clicked.connect(self.edit_selected)
        remove = QPushButton("Remove")
        remove.clicked.connect(self.remove_selected)
        up = QPushButton("Move up")
        up.clicked.connect(lambda: self.move_selected(-1))
        down = QPushButton("Move down")
        down.clicked.connect(lambda: self.move_selected(1))
        for button in (add, edit, remove, up, down):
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
        self.table.setRowCount(len(self._rules))
        for row, rule in enumerate(self._rules):
            values = [
                "yes" if rule.enabled else "",
                rule.name,
                rule.url_pattern,
                rule.filename_pattern,
                rule.rename,
                rule.package_name,
                rule.folder,
                rule.comment,
                "yes" if rule.stop else "",
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column in (2, 3, 4, 6):
                    item.setToolTip(value)
                self.table.setItem(row, column, item)

    def _selected_index(self) -> int:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return rows[0].row() if rows else -1

    def add_rule(self) -> None:
        dialog = RuleEditDialog(PackagizerRule(name=f"Rule {len(self._rules) + 1}"), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._rules.append(dialog.rule())
            self._refresh()
            self.table.selectRow(len(self._rules) - 1)

    def edit_selected(self) -> None:
        index = self._selected_index()
        if index < 0 or index >= len(self._rules):
            return
        dialog = RuleEditDialog(self._rules[index], self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._rules[index] = dialog.rule()
            self._refresh()
            self.table.selectRow(index)

    def remove_selected(self) -> None:
        index = self._selected_index()
        if index < 0 or index >= len(self._rules):
            return
        if QMessageBox.question(self, "Remove rule",
                                f"Remove “{self._rules[index].name}”?") \
                == QMessageBox.StandardButton.Yes:
            self._rules.pop(index)
            self._refresh()
            if self._rules:
                self.table.selectRow(min(index, len(self._rules) - 1))

    def move_selected(self, offset: int) -> None:
        index = self._selected_index()
        target = index + offset
        if index < 0 or target < 0 or target >= len(self._rules):
            return
        self._rules[index], self._rules[target] = self._rules[target], self._rules[index]
        self._refresh()
        self.table.selectRow(target)

    def rules(self) -> list[dict]:
        return [rule.to_dict() for rule in self._rules]


__all__ = ["PackagizerDialog", "RuleEditDialog"]
