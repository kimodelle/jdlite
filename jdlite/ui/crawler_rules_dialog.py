"""LinkCrawler rule manager: ordered URL rewrites and request headers."""
from __future__ import annotations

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
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..crawler_rules import MAX_RULES, CrawlerRule, parse_headers


class CrawlerRuleEditDialog(QDialog):
    def __init__(self, rule: CrawlerRule, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("LinkCrawler rule")
        self.resize(680, 450)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(8)

        self.enabled = QCheckBox("Enabled")
        self.enabled.setChecked(rule.enabled)
        self.name = QLineEdit(rule.name)
        self.name.setPlaceholderText("e.g. API mirror")
        self.pattern = QLineEdit(rule.pattern)
        self.pattern.setPlaceholderText(r"e.g. ^https://old\.example\.com/files/")
        self.replace = QLineEdit(rule.replace)
        self.replace.setPlaceholderText(r"e.g. https://new.example.com/files/\1")
        self.headers = QPlainTextEdit(rule.headers_text())
        self.headers.setPlaceholderText("X-API-Key: …\nReferer: https://example.com/")
        self.headers.setFixedHeight(120)

        form.addRow(self.enabled)
        form.addRow("Name", self.name)
        form.addRow("URL pattern", self.pattern)
        form.addRow("Replace with", self.replace)
        form.addRow("Request headers", self.headers)
        layout.addLayout(form)

        note = QLabel(
            "The first enabled rule whose pattern matches supplies both the "
            "replacement and the headers. The pattern is a Python regular "
            "expression matched anywhere in the URL; <code>\\1</code> and other "
            "capture groups work in the replacement. Leave the replacement empty "
            "to keep the URL, and put one <code>Name: value</code> header per "
            "line. Header values are stored in <code>settings.json</code> and "
            "saved link metadata in <code>downloads.json</code> in plain text. "
            "JDLite's HTTP client does not forward headers when a redirect "
            "changes origin; yt-dlp handles its own redirects. Add a rule for "
            "another origin if it needs the headers."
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
        _headers, error = parse_headers(self.headers.toPlainText())
        if error:
            QMessageBox.warning(self, "LinkCrawler rule", error)
            return
        rule = self.rule()
        error = rule.error()
        if error:
            QMessageBox.warning(self, "LinkCrawler rule", error)
            return
        super().accept()

    def rule(self) -> CrawlerRule:
        headers, _error = parse_headers(self.headers.toPlainText())
        return CrawlerRule(
            enabled=self.enabled.isChecked(),
            name=self.name.text().strip() or "Rule",
            pattern=self.pattern.text().strip(),
            replace=self.replace.text(),
            headers=headers,
        )


class CrawlerRulesDialog(QDialog):
    def __init__(self, rules: list[dict], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("LinkCrawler rules")
        self.resize(960, 480)
        self._rules = [rule for rule in
                       (CrawlerRule.from_dict(item) for item in rules
                        if isinstance(item, dict))
                       if rule is not None][:MAX_RULES]

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Rules run on links you add and on links found by page crawls. "
            "The first enabled rule whose URL pattern matches supplies the "
            "rewrite and request headers. The same headers reach page checks, "
            "yt-dlp metadata and the download."
        )
        intro.setWordWrap(True)
        intro.setProperty("dim", True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["On", "Name", "URL pattern", "Replace with", "Headers"])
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
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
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
                rule.pattern,
                rule.replace,
                ", ".join(rule.headers) if rule.headers else "",
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column in (2, 3):
                    item.setToolTip(value)
                elif column == 4 and rule.headers:
                    item.setToolTip("Values are shown in the editor. "
                                    "They are not displayed here.")
                self.table.setItem(row, column, item)

    def _selected_index(self) -> int:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return rows[0].row() if rows else -1

    def add_rule(self) -> None:
        if len(self._rules) >= MAX_RULES:
            QMessageBox.information(
                self, "LinkCrawler rules",
                f"Use at most {MAX_RULES} rules. Remove one before adding another.")
            return
        dialog = CrawlerRuleEditDialog(
            CrawlerRule(name=f"Rule {len(self._rules) + 1}"), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._rules.append(dialog.rule())
            self._refresh()
            self.table.selectRow(len(self._rules) - 1)

    def edit_selected(self) -> None:
        index = self._selected_index()
        if index < 0 or index >= len(self._rules):
            return
        dialog = CrawlerRuleEditDialog(self._rules[index], self)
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


__all__ = ["CrawlerRuleEditDialog", "CrawlerRulesDialog"]
