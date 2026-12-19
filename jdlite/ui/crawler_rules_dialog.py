"""LinkCrawler website rules: per-site URL rewrites, headers and rule files."""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..crawler_rules import (
    MAX_NAME,
    MAX_PATTERN,
    MAX_REPLACE,
    MAX_RULES,
    SITE_SCRIPTS,
    CrawlerRule,
    RuleFileError,
    builtin_script,
    builtin_script_rule,
    parse_headers,
    read_rules_file,
    write_rules_file,
)


def _rules_phrase(count: int) -> str:
    return f"{count} rule" if count == 1 else f"{count} rules"


class CrawlerRuleEditDialog(QDialog):
    def __init__(self, rule: CrawlerRule, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Website configuration")
        self.resize(700, 470)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(8)

        self.enabled = QCheckBox("Enabled")
        self.enabled.setChecked(rule.enabled)
        self.name = QLineEdit(rule.name)
        self.name.setMaxLength(MAX_NAME)
        self.name.setPlaceholderText("e.g. Takefile files")
        self.pattern = QLineEdit(rule.pattern)
        self.pattern.setMaxLength(MAX_PATTERN)
        self.pattern.setPlaceholderText(r"e.g. ^https://old\.example\.com/files/")
        self.replace = QLineEdit(rule.replace)
        self.replace.setMaxLength(MAX_REPLACE)
        self.replace.setPlaceholderText(r"e.g. https://new.example.com/files/\1")
        self.script = QComboBox()
        self.script.addItem("None (URL rewrite / headers only)", "")
        for key, script in SITE_SCRIPTS.items():
            self.script.addItem(script.label, key)
            self.script.setItemData(
                self.script.count() - 1, script.description,
                Qt.ItemDataRole.ToolTipRole)
        index = self.script.findData(rule.script)
        self.script.setCurrentIndex(index if index >= 0 else 0)
        self.script.setToolTip(
            "Run a built-in page flow for this website. The script detects "
            "file errors, premium-only pages, captcha and the download "
            "countdown, then resolves the download link.")
        self.headers = QPlainTextEdit(rule.headers_text())
        self.headers.setPlaceholderText("X-API-Key: …\nReferer: https://example.com/")
        self.headers.setFixedHeight(120)

        form.addRow(self.enabled)
        form.addRow("Website / rule name", self.name)
        form.addRow("URL pattern", self.pattern)
        form.addRow("Replace with", self.replace)
        form.addRow("Built-in site script", self.script)
        form.addRow("Request headers", self.headers)
        layout.addLayout(form)

        note = QLabel(
            "Each rule is one website scraping configuration. The first enabled "
            "rule whose pattern matches supplies the replacement, the built-in "
            "script and the headers. The pattern is a Python regular expression "
            "matched anywhere in the URL; <code>\\1</code> and other capture "
            "groups work in the replacement. Leave the replacement empty to keep "
            "the URL, and put one <code>Name: value</code> header per line. A "
            "built-in script runs that site's page flow for links matching the "
            "pattern. Header values are stored in <code>settings.json</code>, "
            "saved link metadata in <code>downloads.json</code>, and exported "
            "rule files in plain text. JDLite's HTTP client does not forward "
            "headers when a redirect changes origin; yt-dlp handles its own "
            "redirects. Add a rule for another origin if it needs the headers."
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
            QMessageBox.warning(self, "Website configuration", error)
            return
        rule = self.rule()
        error = rule.error()
        if error:
            QMessageBox.warning(self, "Website configuration", error)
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
            script=str(self.script.currentData() or ""),
        )


class CrawlerRulesDialog(QDialog):
    def __init__(self, rules: list[dict], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("LinkCrawler rules")
        self.resize(1060, 560)
        self.setMinimumSize(820, 420)
        self._rules = [rule for rule in
                       (CrawlerRule.from_dict(item) for item in rules
                        if isinstance(item, dict))
                       if rule is not None][:MAX_RULES]

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        heading_row = QHBoxLayout()
        heading = QLabel("Website scraping configurations")
        font = heading.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() * 1.12)
        heading.setFont(font)
        self.summary_label = QLabel("")
        self.summary_label.setProperty("dim", True)
        heading_row.addWidget(heading)
        heading_row.addStretch(1)
        heading_row.addWidget(self.summary_label)
        layout.addLayout(heading_row)

        intro = QLabel(
            "Each rule stores one website's scraping setup: a URL pattern selects "
            "its links, an optional replacement rewrites them, an optional built-in "
            "script runs that site's page flow, and optional request headers go "
            "with page checks, yt-dlp metadata and downloads. Rules run in order; "
            "the first enabled match wins. Import and export use JSON files, and "
            "exported header values are in plain text."
        )
        intro.setWordWrap(True)
        intro.setProperty("dim", True)
        layout.addWidget(intro)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.add_button = QPushButton("Add website…")
        self.add_button.setToolTip("Create a new website scraping configuration.")
        self.add_button.clicked.connect(self.add_rule)
        self.add_script_button = QPushButton("Add script…")
        self.add_script_button.setToolTip(
            "Add a ready-to-use built-in site script, such as the Ex-Load "
            "download script.")
        script_menu = QMenu(self)
        for key, script in SITE_SCRIPTS.items():
            action = script_menu.addAction(script.label)
            action.setToolTip(script.description)
            action.triggered.connect(
                lambda _checked=False, script_key=key:
                self.add_builtin_script(script_key))
        self.add_script_button.setMenu(script_menu)
        self.import_button = QPushButton("Import…")
        self.import_button.setToolTip(
            "Add website rules from a JSON export. Imported rules go to the end "
            "of the list.")
        self.import_button.clicked.connect(self.import_rules)
        self.export_button = QPushButton("Export…")
        self.export_button.setToolTip(
            "Save all website rules as a JSON file. Header values are included in "
            "plain text.")
        self.export_button.clicked.connect(self.export_rules)
        for button in (self.add_button, self.add_script_button,
                       self.import_button, self.export_button):
            toolbar.addWidget(button)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels([
            "On", "Website / rule", "URL pattern", "Replace with",
            "Script / headers", "Settings",
        ])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.doubleClicked.connect(lambda *_: self.edit_selected())
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(1, 190)
        self.table.setColumnWidth(
            5, max(116, self.fontMetrics().horizontalAdvance("Configure…") + 46))
        layout.addWidget(self.table, 1)

        self.empty_label = QLabel(
            "No website rules yet. Choose Add website…, Add script… or Import… "
            "to add the first configuration."
        )
        self.empty_label.setWordWrap(True)
        self.empty_label.setProperty("dim", True)
        layout.addWidget(self.empty_label)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setProperty("dim", True)
        self.status_label.hide()
        layout.addWidget(self.status_label)

        actions = QHBoxLayout()
        self.remove_button = QPushButton("Remove")
        self.remove_button.setToolTip("Remove the selected website rule.")
        self.remove_button.clicked.connect(self.remove_selected)
        self.up_button = QPushButton("Move up")
        self.up_button.setToolTip("Move the selected rule earlier; earlier rules win.")
        self.up_button.clicked.connect(lambda: self.move_selected(-1))
        self.down_button = QPushButton("Move down")
        self.down_button.setToolTip("Move the selected rule later.")
        self.down_button.clicked.connect(lambda: self.move_selected(1))
        for button in (self.remove_button, self.up_button, self.down_button):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh()

    def _refresh(self) -> None:
        self._set_status("")
        self.table.setRowCount(0)
        self.table.setRowCount(len(self._rules))
        for row, rule in enumerate(self._rules):
            self.table.setItem(row, 0, QTableWidgetItem(""))
            enabled = QCheckBox()
            enabled.setChecked(rule.enabled)
            enabled.setToolTip("Enable or disable this website rule.")
            enabled.toggled.connect(
                lambda checked, index=row: self._set_enabled(index, checked))
            holder = QWidget()
            holder_layout = QHBoxLayout(holder)
            holder_layout.setContentsMargins(0, 0, 0, 0)
            holder_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            holder_layout.addWidget(enabled)
            self.table.setCellWidget(row, 0, holder)
            script = builtin_script(rule.script) if rule.script else None
            header_names = ", ".join(rule.headers) if rule.headers else ""
            if script and header_names:
                script_headers = f"{script.label} · {header_names}"
            elif script:
                script_headers = script.label
            else:
                script_headers = header_names
            values = (
                rule.name,
                rule.pattern,
                rule.replace,
                script_headers,
            )
            for column, value in enumerate(values, start=1):
                item = QTableWidgetItem(value)
                if column in (2, 3):
                    item.setToolTip(value)
                elif column == 4 and (script or rule.headers):
                    item.setToolTip(
                        "Built-in script and header names only. Choose "
                        "Configure… to see and edit the settings.")
                self.table.setItem(row, column, item)
            configure = QPushButton("Configure…")
            configure.setToolTip(f"Open settings for “{rule.name}”.")
            configure.clicked.connect(
                lambda _checked=False, index=row: self.configure_rule(index))
            self.table.setCellWidget(row, 5, configure)
        self._update_summary()

    def _update_summary(self) -> None:
        total = len(self._rules)
        enabled = sum(1 for rule in self._rules if rule.enabled)
        if total:
            noun = "rule" if total == 1 else "rules"
            self.summary_label.setText(f"{total} website {noun} · {enabled} enabled")
        else:
            self.summary_label.setText("No website rules")
        self.empty_label.setVisible(not total)

    def _set_status(self, text: str, path: Path | None = None) -> None:
        self.status_label.setText(text)
        self.status_label.setToolTip(str(path) if path is not None else "")
        self.status_label.setVisible(bool(text))

    def _set_enabled(self, index: int, checked: bool) -> None:
        if 0 <= index < len(self._rules):
            self._rules[index].enabled = checked
            self._update_summary()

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
            CrawlerRule(name=f"Website {len(self._rules) + 1}"), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._rules.append(dialog.rule())
            self._refresh()
            self.table.selectRow(len(self._rules) - 1)

    def add_builtin_script(self, key: str) -> None:
        """Append a ready-to-use rule for a built-in site script."""
        rule = builtin_script_rule(key)
        if rule is None:
            return
        for index, existing in enumerate(self._rules):
            if existing.enabled and existing.script == rule.script:
                self.table.selectRow(index)
                self._set_status(f"“{rule.name}” is already in the list.")
                return
        if len(self._rules) >= MAX_RULES:
            QMessageBox.information(
                self, "LinkCrawler rules",
                f"Use at most {MAX_RULES} rules. Remove one before adding another.")
            return
        self._rules.append(rule)
        self._refresh()
        self.table.selectRow(len(self._rules) - 1)
        self._set_status(f"Added {rule.name}.")

    def configure_rule(self, index: int) -> None:
        if index < 0 or index >= len(self._rules):
            return
        dialog = CrawlerRuleEditDialog(self._rules[index], self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._rules[index] = dialog.rule()
            self._refresh()
            self.table.selectRow(index)

    def edit_selected(self) -> None:
        self.configure_rule(self._selected_index())

    def import_rules(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Import LinkCrawler rules", "",
            "LinkCrawler rule files (*.json);;All files (*)")
        if not path:
            return
        file_path = Path(path)
        try:
            result = read_rules_file(file_path)
        except (OSError, UnicodeDecodeError) as exc:
            QMessageBox.warning(
                self, "Import LinkCrawler rules",
                f"Could not read the rules file: {exc}")
            return
        except RuleFileError as exc:
            QMessageBox.warning(self, "Import LinkCrawler rules", str(exc))
            return
        if not result.rules:
            first = (result.problems[0] if result.problems
                     else "The file contains no website rules.")
            QMessageBox.warning(self, "Import LinkCrawler rules",
                                f"No valid website rules were found.\n\n{first}")
            return
        room = MAX_RULES - len(self._rules)
        if room <= 0:
            QMessageBox.information(
                self, "Import LinkCrawler rules",
                f"The list already has {MAX_RULES} rules. Remove one before importing.")
            return
        accepted = result.rules[:room]
        dropped = len(result.rules) - len(accepted) + result.over_limit
        start = len(self._rules)
        self._rules.extend(accepted)
        self._refresh()
        self.table.selectRow(start)
        self._set_status(
            f"Imported {_rules_phrase(len(accepted))} from {file_path.name}.",
            file_path)
        warnings: list[str] = []
        if result.problems:
            noun = "entry" if len(result.problems) == 1 else "entries"
            warnings.append(
                f"Skipped {len(result.problems)} invalid {noun}. "
                f"First problem: {result.problems[0]}")
        if dropped:
            warnings.append(
                f"The list is limited to {MAX_RULES} rules; "
                f"{_rules_phrase(dropped)} could not be imported.")
        if warnings:
            QMessageBox.warning(self, "Import LinkCrawler rules", "\n\n".join(warnings))

    def export_rules(self) -> None:
        if not self._rules:
            QMessageBox.information(
                self, "Export LinkCrawler rules",
                "There are no website rules to export.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export LinkCrawler rules",
            str(Path.home() / "jdlite-linkcrawler-rules.json"),
            "LinkCrawler rule files (*.json);;All files (*)")
        if not path:
            return
        file_path = Path(path)
        if not file_path.suffix:
            file_path = file_path.with_suffix(".json")
        try:
            write_rules_file(file_path, self._rules)
        except OSError as exc:
            QMessageBox.warning(
                self, "Export LinkCrawler rules",
                f"Could not save the rules file: {exc}")
            return
        self._set_status(
            f"Exported {_rules_phrase(len(self._rules))} to {file_path.name}.",
            file_path)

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
