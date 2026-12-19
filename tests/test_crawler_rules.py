"""LinkCrawler rules: validation, UI reachability and real HTTP downloads."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="jdlite-crawler-rule-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QTimer  # noqa: E402
from PyQt6.QtGui import QAction  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QCheckBox,
    QDialog,
    QMessageBox,
    QPushButton,
)

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.crawler_rules import (  # noqa: E402
    MAX_NAME,
    MAX_PATTERN,
    MAX_REPLACE,
    MAX_RULES,
    SITE_SCRIPTS,
    CrawlerRule,
    CrawlerRules,
    RuleFileError,
    builtin_script_rule,
    export_rules_json,
    import_rules_json,
    parse_headers,
)
from jdlite.engine_ytdlp import _base_command  # noqa: E402
from jdlite.engines import JobOptions  # noqa: E402
from jdlite.extractor import Analyzer, Candidate  # noqa: E402
from jdlite.grabber import LinkGrabber  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.scheduler import Scheduler, ScheduleStore  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.crawler_rules_dialog import (  # noqa: E402
    CrawlerRuleEditDialog,
    CrawlerRulesDialog,
)
from jdlite.ui.grabbview import LinkGrabberPanel  # noqa: E402
from jdlite.ui.mainwindow import MainWindow  # noqa: E402

try:
    from server import LocalServer  # noqa: E402
except ImportError:  # ``python -m unittest tests.test_crawler_rules``
    from tests.server import LocalServer  # noqa: E402


class CrawlerRuleTest(unittest.TestCase):
    def test_roundtrip_and_settings_loading(self):
        rule = CrawlerRule(name="Mirror", pattern=r"/old/", replace="/new/",
                           headers={"X-API-Key": "secret"})
        self.assertEqual(CrawlerRule.from_dict(rule.to_dict()), rule)
        settings = Settings.from_dict({
            "crawler_rules": [rule.to_dict(), "not a rule",
                              {"pattern": "[", "headers": {"X": "1"}}],
        })
        self.assertEqual(len(settings.crawler_rules), 2)
        compiled = CrawlerRules.from_settings(settings.crawler_rules)
        self.assertEqual(len(compiled.rules), 1, "the invalid regex must be skipped")
        self.assertEqual(compiled.apply("https://example.com/old/a.bin").url,
                         "https://example.com/new/a.bin")
        self.assertIn("replacement", CrawlerRule(pattern="example").error())

    def test_builtin_exload_script_rule_roundtrip_and_matching(self):
        self.assertIn("exload", SITE_SCRIPTS)
        rule = builtin_script_rule("exload")
        self.assertIsNotNone(rule)
        self.assertEqual(rule.name, "Ex-Load download script")
        self.assertEqual(rule.script, "exload")
        self.assertEqual(rule.replace, "")
        self.assertEqual(rule.headers, {})
        self.assertEqual(rule.error(), "")
        self.assertIsNone(builtin_script_rule("missing"))
        self.assertEqual(CrawlerRule.from_dict(rule.to_dict()), rule)
        self.assertEqual(import_rules_json(export_rules_json([rule])).rules,
                         [rule])

        compiled = CrawlerRules([rule.to_dict()])
        self.assertEqual(len(compiled.rules), 1,
                         "a script-only rule must not be skipped")
        for url in (
                "https://ex-load.com/dejrtjgrisxv",
                "https://www.ex-load.com/snljuq9p89ew",
                "https://cdn.ex-load.com/dejrtjgrisxv",
                "https://ex-load.com/d/1oei4f177hyq",
                "https://ex-load.com/d/abc123XYZ",
                "https://ex-load.com/dl?id=1oei4f177hyq&op=download1&referer=",
                "https://ex-load.com/dl/?op=download1&id=1oei4f177hyq",
                "https://ex-load.com/7jhq7zlh7tlu/I-III.rar.html"):
            hit = compiled.apply(url)
            self.assertEqual(hit.url, url)
            self.assertEqual(hit.rule, "Ex-Load download script")
            self.assertEqual(hit.script, "exload")
        for url in (
                "https://ex-load.com/",
                "https://ex-load.com/premium/",
                "https://ex-load.com/login",
                "https://ex-load.com/terms",
                "https://other.example/dejrtjgrisxv"):
            self.assertEqual(compiled.apply(url).script, "", url)

    def test_unknown_script_is_rejected_and_imported_rules_skip_it(self):
        rule = CrawlerRule(name="Bad script", pattern="example",
                           script="does-not-exist")
        self.assertIn("Unknown built-in script", rule.error())
        self.assertEqual(CrawlerRules([rule.to_dict()]).rules, [])
        imported = import_rules_json(json.dumps([rule.to_dict(), {
            "name": "Plain rewrite", "pattern": "example",
            "replace": "/new/",
        }]))
        self.assertEqual([item.name for item in imported.rules], ["Plain rewrite"])
        self.assertTrue(any("Unknown built-in script" in problem
                            for problem in imported.problems))

    def test_first_enabled_match_wins(self):
        rules = CrawlerRules([
            {"enabled": False, "name": "off", "pattern": "example",
             "headers": {"X-Wrong": "1"}},
            {"enabled": True, "name": "first", "pattern": r"/old/",
             "replace": "/new/", "headers": {"X-First": "1"}},
            {"enabled": True, "name": "later", "pattern": "example",
             "headers": {"X-Later": "1"}},
        ])
        hit = rules.apply("https://example.com/old/a.bin")
        self.assertEqual(hit.url, "https://example.com/new/a.bin")
        self.assertEqual(hit.headers, {"X-First": "1"})
        self.assertEqual(hit.rule, "first")
        untouched = rules.apply("https://unmatched.test/a.bin")
        self.assertEqual(untouched.url, "https://unmatched.test/a.bin")
        self.assertEqual(untouched.headers, {})
        later = rules.apply("https://other.example/a.bin")
        self.assertEqual(later.headers, {"X-Later": "1"})

    def test_absolute_replacement_is_not_concatenated_into_the_old_url(self):
        rules = CrawlerRules([{
            "name": "absolute mirror", "pattern": r"/old/name\.mp4$",
            "replace": "https://mirror.example/new/renamed.mp4",
        }])
        hit = rules.apply("https://cdn.example/old/name.mp4")
        self.assertEqual(hit.url, "https://mirror.example/new/renamed.mp4")
        with_group = CrawlerRules([{
            "name": "grouped mirror", "pattern": r"/old/(.*)$",
            "replace": r"https://mirror.example/\1",
        }])
        self.assertEqual(
            with_group.apply("https://cdn.example/old/file.mp4").url,
            "https://mirror.example/file.mp4")

    def test_invalid_replacement_is_skipped_not_applied(self):
        rules = CrawlerRules([
            {"name": "broken", "pattern": r"/old/", "replace": "not a URL",
             "headers": {"X-Broken": "1"}},
            {"name": "fallback", "pattern": "example", "headers": {"X-Ok": "1"}},
        ])
        hit = rules.apply("https://example.com/old/a.bin")
        self.assertEqual(hit.url, "https://example.com/old/a.bin")
        self.assertEqual(hit.headers, {"X-Ok": "1"})
        bad_template = CrawlerRules([{
            "name": "bad template", "pattern": r"(x)", "replace": r"\2",
            "headers": {"X-Bad": "1"},
        }])
        self.assertEqual(bad_template.rules, [])

    def test_missing_named_group_is_a_validation_error(self):
        rule = CrawlerRule(pattern=r"(?P<name>x)", replace=r"\g<missing>",
                           headers={"X-Ok": "1"})
        self.assertIn("replacement is not valid", rule.error())
        self.assertEqual(CrawlerRules([rule]).rules, [])

    def test_header_validation_blocks_injection(self):
        headers, error = parse_headers("X-One: 1\n\n# comment\nX-Two: two")
        self.assertEqual(error, "")
        self.assertEqual(headers, {"X-One": "1", "X-Two": "two"})
        _headers, error = parse_headers("Bad Name: value")
        self.assertIn("valid header name", error)
        rule = CrawlerRule(pattern="example",
                           headers={"X-Test": "value\r\nInjected: yes"})
        self.assertIn("control characters", rule.error())
        sanitized = CrawlerRule.from_dict({
            "pattern": "example",
            "headers": {"Bad\nName": "value", "X-Good": "yes"},
        })
        self.assertEqual(sanitized.headers, {"X-Good": "yes"})

    def test_editor_rejects_bad_regex_and_headers(self):
        dialog = CrawlerRuleEditDialog(CrawlerRule(name="test"))
        try:
            dialog.pattern.setText("[")
            with mock.patch("jdlite.ui.crawler_rules_dialog.QMessageBox.warning") as warning:
                dialog.accept()
            warning.assert_called_once()
            self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)

            dialog.pattern.setText(r"/old/")
            with mock.patch("jdlite.ui.crawler_rules_dialog.QMessageBox.warning") as warning:
                dialog.accept()
            warning.assert_called_once()
            self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)

            dialog.headers.setPlainText("Bad Name: value")
            with mock.patch("jdlite.ui.crawler_rules_dialog.QMessageBox.warning") as warning:
                dialog.accept()
            warning.assert_called_once()
            self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)

            dialog.replace.setText(r"\2")
            with mock.patch("jdlite.ui.crawler_rules_dialog.QMessageBox.warning") as warning:
                dialog.accept()
            warning.assert_called_once()
            self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)

            dialog.replace.setText("/new/")
            dialog.headers.setPlainText("X-API-Key: secret")
            dialog.accept()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
            self.assertEqual(dialog.rule().headers, {"X-API-Key": "secret"})
        finally:
            dialog.deleteLater()

    def test_rule_list_caps_at_100_and_moves(self):
        app = QApplication.instance() or QApplication([])
        rules = [{"enabled": True, "name": f"Rule {i}", "pattern": "example",
                  "headers": {"X-Test": "1"}} for i in range(MAX_RULES)]
        dialog = CrawlerRulesDialog(rules)
        try:
            self.assertEqual(dialog.table.rowCount(), MAX_RULES)
            dialog.table.selectRow(0)
            dialog.move_selected(1)
            self.assertEqual(dialog.rules()[1]["name"], "Rule 0")
            with mock.patch(
                    "jdlite.ui.crawler_rules_dialog.QMessageBox.information") as info, \
                    mock.patch(
                        "jdlite.ui.crawler_rules_dialog.CrawlerRuleEditDialog") as editor:
                dialog.add_rule()
            info.assert_called_once()
            editor.assert_not_called()
        finally:
            dialog.deleteLater()
        shortened = CrawlerRulesDialog(rules[:2])
        try:
            shortened.table.selectRow(1)
            with mock.patch(
                    "jdlite.ui.crawler_rules_dialog.QMessageBox.question",
                    return_value=QMessageBox.StandardButton.Yes):
                shortened.remove_selected()
            self.assertEqual(len(shortened.rules()), 1)
            self.assertEqual(shortened.rules()[0]["name"], "Rule 0")
        finally:
            shortened.deleteLater()

    def test_rule_button_emits_request(self):
        app = QApplication.instance() or QApplication([])
        panel = LinkGrabberPanel(apply_theme(app, "dark"))
        received: list[bool] = []
        panel.crawlerRulesRequested.connect(lambda: received.append(True))
        try:
            panel.rules_button.click()
            self.assertEqual(received, [True])
        finally:
            panel.deleteLater()

    def test_rules_dialog_does_not_show_header_values(self):
        dialog = CrawlerRulesDialog([CrawlerRule(
            name="secret", pattern="example", headers={"X-API-Key": "hidden"}).to_dict()])
        try:
            self.assertEqual(dialog.table.rowCount(), 1)
            self.assertEqual(dialog.table.item(0, 4).text(), "X-API-Key")
            self.assertNotIn("hidden", dialog.table.item(0, 4).text())
            self.assertEqual(len(dialog.rules()), 1)
        finally:
            dialog.deleteLater()

    def test_rule_file_roundtrip_and_validation(self):
        rules = [
            CrawlerRule(name="Takefile", pattern=r"takefile\.link/",
                        headers={"X-Key": "secret"}),
            CrawlerRule(enabled=False, name="Mirror", pattern=r"/old/",
                        replace="/new/"),
        ]
        payload = export_rules_json(rules)
        data = json.loads(payload)
        self.assertEqual(data["format"], "jdlite-linkcrawler-rules")
        self.assertEqual(data["version"], 1)
        imported = import_rules_json(payload)
        self.assertEqual(imported.rules, rules)
        self.assertEqual(imported.problems, [])
        self.assertEqual(imported.over_limit, 0)

        plain = import_rules_json(json.dumps([
            rules[0].to_dict(),
            "not a rule",
            {"name": "bad regex", "pattern": "[", "headers": {"X": "1"}},
            {"name": "bad header", "pattern": "example",
             "headers": {"Bad Name": "x"}},
            {"name": "text headers", "pattern": "example",
             "headers": "X-One: 1\nX-Two: two"},
            {"name": "bad header type", "pattern": "example",
             "replace": "/new/", "headers": ["X-One: 1"]},
        ]))
        self.assertEqual([rule.name for rule in plain.rules],
                         ["Takefile", "text headers"])
        self.assertEqual(plain.rules[1].headers, {"X-One": "1", "X-Two": "two"})
        self.assertEqual(len(plain.problems), 4)
        self.assertIn("not a rule object", plain.problems[0])
        self.assertIn("not valid", plain.problems[1])
        self.assertIn("valid header name", plain.problems[2])
        self.assertIn("Headers must be", plain.problems[3])

        many = import_rules_json(json.dumps([
            {"name": f"Rule {i}", "pattern": "example", "headers": {"X": "1"}}
            for i in range(MAX_RULES + 2)
        ]))
        self.assertEqual(len(many.rules), MAX_RULES)
        self.assertEqual(many.over_limit, 2)

        boundary = CrawlerRule(name="n" * MAX_NAME, pattern="p" * MAX_PATTERN,
                               replace="r" * MAX_REPLACE)
        exact = import_rules_json(export_rules_json([boundary]))
        self.assertEqual(exact.rules, [boundary])
        self.assertIn("too long", CrawlerRule(
            name="n" * (MAX_NAME + 1), pattern="example",
            headers={"X": "1"}).error())
        self.assertIn("too long", CrawlerRule(
            pattern="p" * (MAX_PATTERN + 1), headers={"X": "1"}).error())
        self.assertIn("too long", CrawlerRule(
            pattern="example", replace="r" * (MAX_REPLACE + 1)).error())
        overlong = import_rules_json(json.dumps([
            {"name": "n" * (MAX_NAME + 1), "pattern": "example",
             "headers": {"X": "1"}},
            {"name": "long pattern", "pattern": "p" * (MAX_PATTERN + 1),
             "headers": {"X": "1"}},
            {"name": "long replace", "pattern": "example",
             "replace": "r" * (MAX_REPLACE + 1)},
        ]))
        self.assertEqual(overlong.rules, [])
        self.assertEqual(len(overlong.problems), 3)
        self.assertTrue(all("too long" in problem for problem in overlong.problems))

        for bad in (
                "not json", "{}", '{"format": "other", "rules": []}',
                '{"version": 99, "rules": []}',
                '{"version": true, "rules": []}',
                '{"rules": "no"}'):
            with self.assertRaises(RuleFileError):
                import_rules_json(bad)

    def test_each_rule_has_configure_button_and_enabled_toggle(self):
        app = QApplication.instance() or QApplication([])
        dialog = CrawlerRulesDialog([
            CrawlerRule(name="First", pattern="one", headers={"X-One": "1"}).to_dict(),
            CrawlerRule(name="Second", pattern="two", replace="/new/").to_dict(),
        ])
        try:
            self.assertEqual(dialog.table.columnCount(), 6)
            self.assertEqual(dialog.table.horizontalHeaderItem(5).text(), "Settings")
            for row in range(2):
                button = dialog.table.cellWidget(row, 5)
                self.assertIsInstance(button, QPushButton)
                self.assertEqual(button.text(), "Configure…")
            self.assertEqual(dialog.summary_label.text(), "2 website rules · 2 enabled")

            first_check = dialog.table.cellWidget(0, 0).findChild(QCheckBox)
            self.assertIsNotNone(first_check)
            self.assertTrue(first_check.isChecked())
            first_check.setChecked(False)
            self.assertFalse(dialog.rules()[0]["enabled"])
            self.assertEqual(dialog.summary_label.text(), "2 website rules · 1 enabled")
            self.assertEqual(dialog.table.item(0, 4).text(), "X-One")

            replacement = CrawlerRule(name="Second updated", pattern="two",
                                      replace="/changed/")
            with mock.patch(
                    "jdlite.ui.crawler_rules_dialog.CrawlerRuleEditDialog") as editor:
                editor.return_value.exec.return_value = QDialog.DialogCode.Accepted
                editor.return_value.rule.return_value = replacement
                dialog.table.cellWidget(1, 5).click()
            editor.assert_called_once()
            self.assertEqual(editor.call_args.args[0].name, "Second")
            self.assertEqual(dialog.rules()[1]["name"], "Second updated")
            self.assertEqual(dialog._selected_index(), 1)

            dialog.table.selectRow(1)
            with mock.patch(
                    "jdlite.ui.crawler_rules_dialog.CrawlerRuleEditDialog") as editor:
                editor.return_value.exec.return_value = QDialog.DialogCode.Rejected
                dialog.edit_selected()
            editor.assert_called_once()
            self.assertEqual(dialog.rules()[1]["name"], "Second updated")
        finally:
            dialog.deleteLater()

    def test_script_editor_and_add_script_preset(self):
        app = QApplication.instance() or QApplication([])
        rule = builtin_script_rule("exload")
        editor = CrawlerRuleEditDialog(rule)
        try:
            self.assertEqual(editor.script.currentData(), "exload")
            self.assertEqual(editor.rule(), rule)
        finally:
            editor.deleteLater()

        custom = CrawlerRuleEditDialog(CrawlerRule(
            name="Custom ex-load rule", pattern=r"^https://mirror\.example/"))
        try:
            self.assertEqual(custom.script.currentData(), "")
            index = custom.script.findData("exload")
            self.assertGreater(index, 0)
            custom.script.setCurrentIndex(index)
            custom.headers.setPlainText("Referer: https://ex-load.com/")
            edited = custom.rule()
            self.assertEqual(edited.script, "exload")
            self.assertEqual(edited.headers, {"Referer": "https://ex-load.com/"})
            self.assertEqual(edited.error(), "")
        finally:
            custom.deleteLater()

        dialog = CrawlerRulesDialog([])
        try:
            self.assertIsNotNone(dialog.add_script_button.menu())
            labels = [action.text() for action in
                      dialog.add_script_button.menu().actions()]
            self.assertIn("Ex-Load download script", labels)
            dialog.add_builtin_script("exload")
            rules = dialog.rules()
            self.assertEqual(len(rules), 1)
            self.assertEqual(rules[0]["script"], "exload")
            self.assertEqual(rules[0]["name"], "Ex-Load download script")
            self.assertEqual(dialog.table.item(0, 4).text(),
                             "Ex-Load download script")
            self.assertEqual(dialog.table.rowCount(), 1)

            dialog.add_builtin_script("exload")
            self.assertEqual(len(dialog.rules()), 1,
                             "an enabled script rule is not added twice")
            self.assertIn("already in the list", dialog.status_label.text())
        finally:
            dialog.deleteLater()

        disabled = CrawlerRule(name="Ex-Load download script",
                               pattern=rule.pattern, enabled=False,
                               script="exload")
        dialog = CrawlerRulesDialog([disabled.to_dict()])
        try:
            dialog.add_builtin_script("exload")
            self.assertEqual(len(dialog.rules()), 2,
                             "a disabled preset may be added again")
            self.assertEqual(dialog.rules()[1]["enabled"], True)
        finally:
            dialog.deleteLater()

        full = CrawlerRulesDialog([CrawlerRule(
            name=f"Rule {i}", pattern="example",
            headers={"X": "1"}).to_dict() for i in range(MAX_RULES)])
        try:
            with mock.patch(
                    "jdlite.ui.crawler_rules_dialog.QMessageBox.information") as info:
                full.add_builtin_script("exload")
            info.assert_called_once()
            self.assertEqual(len(full.rules()), MAX_RULES)
        finally:
            full.deleteLater()

    def test_rule_import_and_export_buttons_use_json_files(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "site-rules.json"
            source.write_text(export_rules_json([
                CrawlerRule(name="Imported", pattern="example",
                            headers={"X-Key": "secret"}),
                CrawlerRule(enabled=False, name="Disabled", pattern="other/",
                            replace="/new/"),
            ]), encoding="utf-8")
            dialog = CrawlerRulesDialog([CrawlerRule(
                name="Local", pattern="local", replace="/v2/").to_dict()])
            try:
                with mock.patch(
                        "jdlite.ui.crawler_rules_dialog.QFileDialog.getOpenFileName",
                        return_value=(str(source), "")):
                    dialog.import_rules()
                self.assertEqual([rule["name"] for rule in dialog.rules()],
                                 ["Local", "Imported", "Disabled"])
                self.assertFalse(dialog.rules()[2]["enabled"])
                self.assertEqual(dialog.table.rowCount(), 3)
                self.assertEqual(dialog._selected_index(), 1)
                self.assertIn("Imported 2 rules", dialog.status_label.text())
                self.assertFalse(dialog.status_label.isHidden())

                target = tmp_path / "exported-rules"
                with mock.patch(
                        "jdlite.ui.crawler_rules_dialog.QFileDialog.getSaveFileName",
                        return_value=(str(target), "")):
                    dialog.export_rules()
                exported = target.with_suffix(".json")
                self.assertTrue(exported.exists())
                self.assertEqual(exported.stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(tmp_path.glob(".*.tmp")), [])
                loaded = import_rules_json(exported.read_text(encoding="utf-8"))
                self.assertEqual(len(loaded.rules), 3)
                self.assertEqual(loaded.rules[1].headers, {"X-Key": "secret"})
                self.assertIn("Exported 3 rules", dialog.status_label.text())
                self.assertEqual(dialog.status_label.toolTip(), str(exported))

                before = exported.read_text(encoding="utf-8")
                with mock.patch("jdlite.crawler_rules.os.replace",
                                side_effect=OSError("disk full")), \
                     mock.patch(
                        "jdlite.ui.crawler_rules_dialog.QMessageBox.warning") as warning, \
                     mock.patch(
                        "jdlite.ui.crawler_rules_dialog.QFileDialog.getSaveFileName",
                        return_value=(str(exported), "")):
                    dialog.export_rules()
                warning.assert_called_once()
                self.assertEqual(exported.read_text(encoding="utf-8"), before)
                self.assertEqual(list(tmp_path.glob(".*.tmp")), [])
            finally:
                dialog.deleteLater()

    def test_import_reports_problems_and_respects_the_rule_limit(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mixed = tmp_path / "mixed.json"
            mixed.write_text(json.dumps([
                {"name": "Good", "pattern": "good", "headers": {"X": "1"}},
                {"name": "Bad", "pattern": "["},
                "not an object",
            ]), encoding="utf-8")
            dialog = CrawlerRulesDialog([])
            try:
                with mock.patch(
                        "jdlite.ui.crawler_rules_dialog.QFileDialog.getOpenFileName",
                        return_value=(str(mixed), "")), \
                     mock.patch(
                        "jdlite.ui.crawler_rules_dialog.QMessageBox.warning") as warning:
                    dialog.import_rules()
                warning.assert_called_once()
                message = warning.call_args.args[2]
                self.assertIn("Skipped 2 invalid entries", message)
                self.assertEqual([rule["name"] for rule in dialog.rules()], ["Good"])
                self.assertEqual(dialog.status_label.text(),
                                 f"Imported 1 rule from {mixed.name}.")

                two = tmp_path / "two.json"
                two.write_text(export_rules_json([
                    CrawlerRule(name="Extra one", pattern="one", headers={"X": "1"}),
                    CrawlerRule(name="Extra two", pattern="two", headers={"X": "2"}),
                ]), encoding="utf-8")
                nearly_full = CrawlerRulesDialog([
                    CrawlerRule(name=f"Rule {i}", pattern="example",
                                headers={"X": "1"}).to_dict()
                    for i in range(MAX_RULES - 1)
                ])
                try:
                    with mock.patch(
                            "jdlite.ui.crawler_rules_dialog.QFileDialog.getOpenFileName",
                            return_value=(str(two), "")), \
                         mock.patch(
                            "jdlite.ui.crawler_rules_dialog.QMessageBox.warning") as warning:
                        nearly_full.import_rules()
                    warning.assert_called_once()
                    self.assertIn("1 rule could not be imported",
                                  warning.call_args.args[2])
                    self.assertEqual(len(nearly_full.rules()), MAX_RULES)
                    self.assertEqual(nearly_full.rules()[-1]["name"], "Extra one")
                    self.assertEqual(nearly_full.summary_label.text(),
                                     f"{MAX_RULES} website rules · {MAX_RULES} enabled")
                finally:
                    nearly_full.deleteLater()

                empty = CrawlerRulesDialog([])
                try:
                    self.assertFalse(empty.empty_label.isHidden())
                    with mock.patch(
                            "jdlite.ui.crawler_rules_dialog.QFileDialog.getSaveFileName") as save, \
                         mock.patch(
                            "jdlite.ui.crawler_rules_dialog.QMessageBox.information") as info:
                        empty.export_rules()
                    info.assert_called_once()
                    save.assert_not_called()
                finally:
                    empty.deleteLater()
            finally:
                dialog.deleteLater()


class CrawlerRuleHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="jdlite-crawler-http-")
        self.accounts = AccountStore(Path(self.tmp) / "accounts.json")
        self.store = mock.patch.object(
            DownloadManager, "_store_path",
            return_value=Path(self.tmp) / "downloads.json")
        self.store.start()

    def tearDown(self) -> None:
        self.store.stop()

    def _links(self, settings: Settings, url: str):
        events: list[tuple[str, dict]] = []
        analyzer = Analyzer(settings, self.accounts,
                            lambda kind, **payload: events.append((kind, payload)))
        analyzer.run([url])
        return [payload["candidate"] for kind, payload in events
                if kind == "link" and payload.get("candidate") is not None]

    def _download(self, settings: Settings, candidate):
        manager = DownloadManager(settings, self.accounts, StatsTracker())
        try:
            package = manager.add_package("Ruled")
            link = manager.add_link(
                package, url=candidate.url, name=candidate.name,
                size=candidate.size, host=candidate.host, engine=candidate.engine,
                comment=candidate.comment, referer=candidate.referer,
                meta=candidate.meta)
            self.assertIsNotNone(link)
            manager.start_links([link.uid])
            deadline = time.time() + 20
            while time.time() < deadline and link.state not in (
                    State.FINISHED, State.FAILED):
                self.app.processEvents()
                manager.tick()
                time.sleep(0.02)
            return link
        finally:
            manager.shutdown()

    def test_rewrite_and_headers_reach_probe_and_download(self):
        payload = b"rule payload " + bytes(range(256)) * 30
        with LocalServer(
                payload, payloads={"/new/file.bin": payload},
                required_headers={"X-API-Key": "secret"},
                header_gate="/new") as server:
            settings = Settings(download_dir=self.tmp)
            settings.crawler_rules = [{
                "enabled": True, "name": "mirror",
                "pattern": r"/old/file\.bin$",
                "replace": "/new/file.bin",
                "headers": {"X-API-Key": "secret",
                            "User-Agent": "RuleProbe/1.0"},
            }]
            links = self._links(settings, server.url("/old/file.bin"))
            self.assertEqual(len(links), 1)
            candidate = links[0]
            self.assertTrue(candidate.url.endswith("/new/file.bin"))
            self.assertEqual(candidate.meta["headers"], {
                "X-API-Key": "secret", "User-Agent": "RuleProbe/1.0"})
            self.assertEqual(server.last_headers(), {"X-API-Key": "secret"})
            self.assertEqual(server.last_user_agent(), "RuleProbe/1.0")
            self.assertEqual(server.handler.gate_failures, 0)

            link = self._download(settings, candidate)
            self.assertEqual(link.state, State.FINISHED, link.error)
            self.assertEqual(Path(link.path).read_bytes(), payload)
            self.assertEqual(server.last_headers(), {"X-API-Key": "secret"})
            self.assertEqual(server.last_user_agent(), "RuleProbe/1.0")
            self.assertEqual(server.handler.gate_failures, 0)

    def test_overlapping_rules_keep_the_first_rule_headers(self):
        payload = b"overlap" * 20
        with LocalServer(payload, payloads={"/new/file.bin": payload}) as server:
            settings = Settings(download_dir=self.tmp)
            settings.crawler_rules = [
                {"enabled": True, "name": "first", "pattern": r"/old/",
                 "replace": "/new/", "headers": {"X-First": "1"}},
                {"enabled": True, "name": "later", "pattern": r"/new/",
                 "headers": {"X-Second": "2"}},
            ]
            links = self._links(settings, server.url("/old/file.bin"))
            self.assertEqual(len(links), 1)
            self.assertTrue(links[0].url.endswith("/new/file.bin"))
            self.assertEqual(links[0].meta["headers"], {"X-First": "1"})

    def test_custom_headers_do_not_follow_cross_origin_redirects(self):
        payload = b"redirect target" * 30
        with LocalServer(payload) as target:
            with LocalServer(b"", redirect_to=target.url("/final.bin")) as source:
                settings = Settings(download_dir=self.tmp)
                settings.crawler_rules = [{
                    "enabled": True, "name": "origin only",
                    "pattern": r"/redirect-away$",
                    "headers": {"X-Secret": "token"},
                }]
                links = self._links(settings, source.url("/redirect-away"))
                self.assertEqual(len(links), 1)
                candidate = links[0]
                self.assertEqual(candidate.meta["headers"], {"X-Secret": "token"})
                self.assertEqual(source.last_all_headers().get("X-Secret"), "token")
                self.assertNotIn("X-Secret", target.last_all_headers())
                link = self._download(settings, candidate)
                self.assertEqual(link.state, State.FINISHED, link.error)
                self.assertNotIn("X-Secret", target.last_all_headers())

    def test_emitted_media_candidate_gets_rewritten(self):
        settings = Settings(download_dir=self.tmp)
        settings.crawler_rules = [{
            "enabled": True, "name": "cdn mirror",
            "pattern": r"^https://cdn\.example/a\.mp4$",
            "replace": "https://mirror.example/new/renamed.mp4",
            "headers": {"X-Rule": "1"},
        }]
        events: list[tuple[str, dict]] = []
        analyzer = Analyzer(settings, self.accounts,
                            lambda kind, **payload: events.append((kind, payload)))
        analyzer._emit("link", key="playlist", candidate=Candidate.make(
            "https://cdn.example/a.mp4", engine="ytdlp"))
        candidate = events[-1][1]["candidate"]
        self.assertEqual(candidate.url, "https://mirror.example/new/renamed.mp4")
        self.assertEqual(candidate.host, "mirror.example")
        self.assertEqual(candidate.name, "renamed.mp4")
        self.assertEqual(candidate.meta["headers"], {"X-Rule": "1"})

    def test_ytdlp_command_prefers_the_rule_user_agent(self):
        command = _base_command("yt-dlp", JobOptions(
            dest=Path("."), headers={"User-Agent": "Rule/1", "X-Test": "1"},
            user_agent="Default/1"))
        self.assertEqual(command.count("--user-agent"), 1)
        self.assertEqual(command[command.index("--user-agent") + 1], "Rule/1")
        self.assertIn("X-Test: 1", command)

    def test_page_link_is_rewritten_before_the_media_filter(self):
        payload = b"rewritten page link " * 30
        page = b'<html><body><a href="/old/download">file</a></body></html>'
        with LocalServer(
                payload, payloads={"/new/file.mp4": payload},
                pages={"/page": page}) as server:
            settings = Settings(download_dir=self.tmp)
            settings.crawler_rules = [{
                "enabled": True, "name": "page rewrite",
                "pattern": r"/old/download$", "replace": "/new/file.mp4",
                "headers": {"X-Page": "1"},
            }]
            links = self._links(settings, server.url("/page"))
            found = [candidate for candidate in links
                     if candidate.url.endswith("/new/file.mp4")]
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].meta["headers"], {"X-Page": "1"})
            link = self._download(settings, found[0])
            self.assertEqual(link.state, State.FINISHED, link.error)
            self.assertEqual(Path(link.path).read_bytes(), payload)

    def test_header_rule_reaches_a_page_crawled_link(self):
        payload = b"crawled with header " * 80
        page = b'<html><body><a href="/ruled/file.bin">file</a></body></html>'
        with LocalServer(
                payload, payloads={"/ruled/file.bin": payload},
                pages={"/page": page},
                required_headers={"X-Rule": "page-secret"},
                header_gate="/ruled") as server:
            settings = Settings(download_dir=self.tmp)
            settings.crawler_rules = [{
                "enabled": True, "name": "page files", "pattern": r"/ruled/",
                "replace": "", "headers": {"X-Rule": "page-secret"},
            }]
            links = self._links(settings, server.url("/page"))
            found = [candidate for candidate in links
                     if candidate.url.endswith("/ruled/file.bin")]
            self.assertEqual(len(found), 1)
            candidate = found[0]
            self.assertEqual(candidate.meta["headers"], {"X-Rule": "page-secret"})
            link = self._download(settings, candidate)
            self.assertEqual(link.state, State.FINISHED, link.error)
            self.assertEqual(Path(link.path).read_bytes(), payload)
            self.assertEqual(server.last_headers(), {"X-Rule": "page-secret"})
            self.assertEqual(server.handler.gate_failures, 0)


class CrawlerRuleWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @contextmanager
    def _window(self, tmp: str):
        settings = Settings(download_dir=tmp)
        settings.tray_enabled = False
        settings.clipboard_monitor = False
        settings.notify = False
        settings.close_to_tray = False
        config = Path(tmp) / "config"
        config.mkdir(parents=True, exist_ok=True)
        colors = apply_theme(self.app, "dark")
        with (mock.patch("jdlite.manager.config_dir", return_value=config),
              mock.patch("jdlite.ui.mainwindow.config_dir", return_value=config),
              mock.patch("jdlite.ui.mainwindow.save_settings") as save):
            accounts = AccountStore(Path(tmp) / "accounts.json")
            manager = DownloadManager(settings, accounts, StatsTracker())
            grabber = LinkGrabber(settings, accounts)
            scheduler = Scheduler(ScheduleStore(config / "schedule.json"))
            window = MainWindow(settings, accounts, StatsTracker(), manager,
                                grabber, scheduler, colors)
            window.show()
            self.app.processEvents()
            try:
                yield window, save
            finally:
                window._really_quit = True
                window._ui_timer.stop()
                grabber.stop()
                manager.shutdown()
                scheduler._timer.stop()
                window.hide()
                window.deleteLater()
                self.app.processEvents()
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def test_real_window_menu_action_saves_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, save):
                actions = [action for action in window.findChildren(QAction)
                           if "LinkCrawler rules" in action.text()]
                self.assertEqual(len(actions), 1)

                seen: list[object] = []

                def accept_dialog() -> None:
                    dialog = self.app.activeModalWidget()
                    seen.append(dialog)
                    if isinstance(dialog, CrawlerRulesDialog):
                        dialog._rules.append(CrawlerRule(
                            name="Saved", pattern="example",
                            headers={"X-Key": "secret"}))
                        dialog._refresh()
                        dialog.accept()

                QTimer.singleShot(100, accept_dialog)
                actions[0].trigger()
                self.assertEqual(len(seen), 1)
                self.assertIsInstance(seen[0], CrawlerRulesDialog)
                self.assertEqual(window.settings.crawler_rules[0]["name"], "Saved")
                self.assertEqual(window.settings.crawler_rules[0]["headers"],
                                 {"X-Key": "secret"})
                save.assert_called_once()


if __name__ == "__main__":
    unittest.main()
