"""Tests for the LinkGrabber workflow additions.

Covers the pure Packagizer rule engine, grabbed-link rename/folder/merge
operations, and the hand-off into the download manager.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

_TMP = Path(tempfile.mkdtemp(prefix="jdlite-grabber-feature-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))

from PyQt6.QtGui import QAction  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QMenu  # noqa: E402

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.clipboardsource import ClipboardSource  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.extractor import Candidate  # noqa: E402
from jdlite.grabber import GrabLink, GrabPackage, LinkGrabber  # noqa: E402
from jdlite.linkfilter import GrabFilter  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.packagizer import PackagizerRule, prepare_package  # noqa: E402
from jdlite.scheduler import Scheduler, ScheduleStore  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.grabbview import LinkGrabberPanel  # noqa: E402
from jdlite.ui.mainwindow import MainWindow  # noqa: E402
from jdlite.ytdlp_artifacts import completed_streams  # noqa: E402
from tests.test_clipboard_source import FakeBridge  # noqa: E402
from server import LocalServer  # noqa: E402


class PackagizerTest(unittest.TestCase):
    def test_rename_package_folder_and_comment(self):
        prepared = prepare_package(
            [{
                "enabled": True,
                "name": "Rename release",
                "url_pattern": r"/files/",
                "filename_pattern": r"^(.+)\.zip$",
                "rename": r"\1-archive.zip",
                "package_name": "Archive",
                "folder": "Archive/2026",
                "comment": "matched release",
            }],
            "Original",
            "",
            "",
            [{"url": "https://example.com/files/release.zip", "name": "release.zip"}],
        )
        self.assertEqual(prepared.name, "Archive")
        self.assertEqual(prepared.folder, "Archive/2026")
        self.assertEqual(prepared.comment, "matched release")
        self.assertEqual(prepared.items[0].name, "release-archive.zip")

    def test_stop_after_rule_skips_later_rules(self):
        prepared = prepare_package(
            [
                {"enabled": True, "filename_pattern": "^a", "rename": "b", "stop": True},
                {"enabled": True, "filename_pattern": "b", "rename": "c"},
            ],
            "Package", "", "",
            [{"url": "https://example.com/a.bin", "name": "a.bin"}],
        )
        self.assertEqual(prepared.items[0].name, "b.bin")

    def test_disabled_and_invalid_rules_are_inert(self):
        with self.assertLogs("jdlite.packagizer", level="WARNING"):
            prepared = prepare_package(
                [
                    {"enabled": False, "filename_pattern": "^a", "rename": "b"},
                    {"enabled": True, "url_pattern": "[", "package_name": "Broken"},
                    {"enabled": True, "package_name": "Too broad"},
                ],
                "Package", "", "",
                [{"url": "https://example.com/a.bin", "name": "a.bin"}],
            )
        self.assertEqual(prepared.name, "Package")
        self.assertEqual(prepared.items[0].name, "a.bin")

    def test_first_package_action_wins_but_renames_chain(self):
        prepared = prepare_package(
            [
                {"enabled": True, "url_pattern": "example", "filename_pattern": "^a",
                 "rename": "b", "package_name": "First", "comment": "one"},
                {"enabled": True, "url_pattern": "example", "filename_pattern": "^b",
                 "rename": "c", "package_name": "Second", "comment": "two"},
            ],
            "Original", "", "initial",
            [{"url": "https://example.com/a.bin", "name": "a.bin"}],
        )
        self.assertEqual(prepared.name, "First")
        self.assertEqual(prepared.comment, "initial  one  two")
        self.assertEqual(prepared.items[0].name, "c.bin")

    def test_rule_roundtrip_and_settings_lists(self):
        rule = PackagizerRule(name="test", url_pattern="example", stop=True)
        self.assertEqual(PackagizerRule.from_dict(rule.to_dict()), rule)
        settings = Settings.from_dict({
            "packagizer_rules": [rule.to_dict(), "not a rule"],
            "grabber_views": [{"name": "PDFs", "pattern": r"[.]pdf$", "regex": True}],
            "grabber_filters": [{"name": "No text", "pattern": "txt",
                                "regex": False, "enabled": True}],
        })
        self.assertEqual(len(settings.packagizer_rules), 1)
        self.assertEqual(settings.grabber_views[0]["name"], "PDFs")
        self.assertEqual(settings.grabber_filters[0]["name"], "No text")
        self.assertTrue(GrabFilter.from_dict(settings.grabber_filters[0]).matches(["a.txt"]))


class GrabberFeaturesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_merge_refuses_folder_conflict_and_dedupes(self):
        with tempfile.TemporaryDirectory() as tmp:
            grabber = LinkGrabber(Settings(download_dir=tmp),
                                  AccountStore(Path(tmp) / "accounts.json"))
            try:
                first = GrabPackage(
                    key="first", name="Same", folder="/tmp/shared",
                    links=[GrabLink(url="https://example.com/a", name="a.bin")],
                )
                second = GrabPackage(
                    key="second", name="Same", folder="/tmp/second",
                    links=[
                        GrabLink(url="https://example.com/a", name="duplicate.bin"),
                        GrabLink(url="https://example.com/b", name="b.bin"),
                    ],
                )
                grabber.packages = [first, second]
                grabber._by_key = {"first": first, "second": second}
                self.assertEqual(grabber.merge_packages(["first", "second"]), 0)
                self.assertIn("different download folders", grabber.last_merge_error)
                self.assertEqual(grabber.packages, [first, second])
                self.assertEqual(len(first.links), 1)

                second.folder = "/tmp/shared"
                self.assertEqual(grabber.merge_packages(["first", "second"]), 1)
                self.assertEqual(grabber.last_merge_error, "")
                self.assertEqual(grabber.packages, [first])
                self.assertEqual([link.name for link in first.links], ["a.bin", "b.bin"])
                self.assertEqual(first.folder, "/tmp/shared")
                self.assertNotIn("second", grabber._by_key)
            finally:
                grabber.stop()

    def test_packagizer_dialog_rejects_unresolvable_folder(self):
        from jdlite.ui.packagizer_dialog import RuleEditDialog

        dialog = RuleEditDialog(PackagizerRule(name="bad folder",
                                               url_pattern="example"))
        try:
            dialog.folder.setText("~nosuchuser/../../escape")
            with mock.patch("jdlite.ui.packagizer_dialog.QMessageBox.warning") as warning:
                dialog.accept()
            warning.assert_called_once()
            self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        finally:
            dialog.deleteLater()

    def test_rename_and_package_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            grabber = LinkGrabber(Settings(download_dir=tmp),
                                  AccountStore(Path(tmp) / "accounts.json"))
            try:
                link = GrabLink(url="https://example.com/a.bin", name="a.bin")
                package = GrabPackage(key="pkg", name="Package", links=[link])
                grabber.packages = [package]
                grabber._by_key = {"pkg": package}
                self.assertTrue(grabber.rename_link(link.uid, "renamed.bin"))
                self.assertEqual(link.name, "renamed.bin")
                self.assertEqual(grabber.set_package_folder(["pkg"], "/tmp/elsewhere"), 1)
                self.assertEqual(package.folder, "/tmp/elsewhere")
                self.assertEqual(grabber.set_package_folder(["pkg"], ""), 1)
                self.assertEqual(package.folder, "")
            finally:
                grabber.stop()

    def test_selection_folder_handles_packages_and_individual_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            grabber = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            try:
                a = GrabLink(url="https://example.com/a.bin", name="a.bin")
                b = GrabLink(url="https://example.com/b.bin", name="b.bin")
                c = GrabLink(url="https://example.com/c.bin", name="c.bin")
                first = GrabPackage(key="first", name="First", links=[a, b])
                second = GrabPackage(
                    key="second", name="Second", folder="/old", links=[c])
                grabber.packages = [first, second]
                grabber._by_key = {"first": first, "second": second}
                custom = str(Path(tmp) / "custom")

                self.assertEqual(
                    grabber.set_selection_folder([], [a.uid, c.uid], custom), 2)
                self.assertEqual(a.folder, custom)
                self.assertEqual(b.folder, "")
                self.assertEqual(c.folder, custom)
                self.assertEqual(first.folder, "")
                self.assertEqual(second.folder, "/old")

                self.assertEqual(
                    grabber.set_selection_folder(["second"], [c.uid], "/whole"), 1)
                self.assertEqual(second.folder, "/whole")
                self.assertEqual(c.folder, "")
                self.assertEqual(
                    grabber.set_selection_folder(["first"], [a.uid, b.uid], ""), 1)
                self.assertEqual(first.folder, "")
                self.assertEqual(a.folder, "")
                self.assertEqual(grabber.set_selection_folder([], [c.uid], ""), 0)
                self.assertEqual(grabber.set_selection_folder([], [a.uid], custom), 1)
                grabber.save()
            finally:
                grabber.stop()

            restored = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            try:
                self.assertEqual(restored.find_link(a.uid)[1].folder, custom)
                self.assertEqual(restored.find_link(b.uid)[1].folder, "")
            finally:
                restored.stop()


class GrabberPersistenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_packages_and_links_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            settings = Settings(download_dir=tmp)
            accounts = AccountStore(Path(tmp) / "accounts.json")
            first = LinkGrabber(settings, accounts, store_path=store)
            try:
                first._run += 1
                run = first._run
                candidate = Candidate.make(
                    "https://example.com/video.mp4",
                    name="video.mp4",
                    size=1234,
                    engine="ytdlp",
                    availability="online",
                    comment="17:14 Example extractor",
                    referer="https://example.com/page",
                    meta={
                        "quality": {"format": "137"},
                        "media": {"duration": 12},
                        "cookies": [{"name": "sid", "value": "secret"}],
                        "headers": {"Cookie": "sid=secret", "X-Test": "ok"},
                    },
                )
                first._events.put(("package", {
                    "run": run, "key": "pkg", "name": "Package",
                    "comment": "ready to move",
                }))
                first._events.put(("link", {
                    "run": run, "key": "pkg", "candidate": candidate,
                }))
                first._drain()
                self.assertEqual(first.link_count(), 1)
                link = first.packages[0].links[0]
                self.assertEqual(
                    first.set_package_folder(["pkg"], str(Path(tmp) / "out")), 1)

                QTest.qWait(900)
                self.assertTrue(store.exists(), "the changed signal must save")
                saved_text = store.read_text(encoding="utf-8")
                self.assertNotIn("secret", saved_text)
                payload = json.loads(saved_text)
                self.assertEqual(payload["version"], 1)
                self.assertEqual(len(payload["packages"]), 1)
                self.assertEqual(store.stat().st_mode & 0o777, 0o600)
            finally:
                first.stop()

            second = LinkGrabber(settings, accounts, store_path=store)
            try:
                self.assertEqual(second.link_count(), 1)
                self.assertEqual(len(second.packages), 1)
                restored_package = second.packages[0]
                self.assertEqual(restored_package.key, "pkg")
                self.assertEqual(restored_package.name, "Package")
                self.assertEqual(restored_package.comment, "ready to move")
                self.assertEqual(restored_package.folder, str(Path(tmp) / "out"))
                restored_link = restored_package.links[0]
                self.assertEqual(restored_link.uid, link.uid)
                self.assertEqual(restored_link.url, link.url)
                self.assertEqual(restored_link.name, "video.mp4")
                self.assertEqual(restored_link.size, 1234)
                self.assertEqual(restored_link.host, "example.com")
                self.assertEqual(restored_link.engine, "ytdlp")
                self.assertEqual(restored_link.availability, "online")
                self.assertEqual(restored_link.comment, "17:14 Example extractor")
                self.assertEqual(restored_link.referer, "https://example.com/page")
                self.assertEqual(
                    restored_link.meta,
                    {"quality": {"format": "137"},
                     "media": {"duration": 12},
                     "headers": {"X-Test": "ok"}})
            finally:
                second.stop()

            third = LinkGrabber(settings, accounts, store_path=store)
            try:
                third.clear()
                self.assertEqual(
                    json.loads(store.read_text(encoding="utf-8"))["packages"], [])
            finally:
                third.stop()

            fourth = LinkGrabber(settings, accounts, store_path=store)
            try:
                self.assertEqual(fourth.packages, [])
                self.assertEqual(fourth.link_count(), 0)
            finally:
                fourth.stop()

    def test_empty_background_save_keeps_a_non_empty_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            store.write_text(json.dumps({
                "version": 1,
                "packages": [{
                    "key": "seed",
                    "name": "Seed package",
                    "links": [{"url": "https://example.com/seed.bin",
                               "name": "seed.bin"}],
                }],
            }), encoding="utf-8")
            grabber = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            self.assertEqual(grabber.link_count(), 1)
            # Simulate a stale or buggy writer that holds an empty list while
            # the disk still has the user's grabbed links.
            grabber.packages.clear()
            grabber._by_key.clear()
            grabber.save()
            saved = json.loads(store.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["packages"]), 1)
            grabber.stop()
            saved = json.loads(store.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["packages"]), 1)

    def test_clear_writes_empty_but_keeps_the_previous_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            store.write_text(json.dumps({
                "version": 1,
                "packages": [{
                    "key": "seed",
                    "name": "Seed package",
                    "links": [{"url": "https://example.com/seed.bin",
                               "name": "seed.bin"}],
                }],
            }), encoding="utf-8")
            grabber = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            grabber.clear()
            saved = json.loads(store.read_text(encoding="utf-8"))
            self.assertEqual(saved["packages"], [])
            backup = Path(str(store) + ".bak")
            self.assertTrue(backup.exists(), "clear did not keep a backup")
            grabber.stop()
            old = json.loads(backup.read_text(encoding="utf-8"))
            self.assertEqual(len(old["packages"]), 1,
                             "stop overwrote the last non-empty backup")

    def test_stale_writer_cannot_revive_after_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            store.write_text(json.dumps({
                "version": 1,
                "packages": [{
                    "key": "seed",
                    "name": "Seed package",
                    "links": [{"url": "https://example.com/seed.bin",
                               "name": "seed.bin"}],
                }],
            }), encoding="utf-8")
            first = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            second = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            try:
                self.assertEqual(first.link_count(), 1)
                self.assertEqual(second.link_count(), 1)
                first.clear()
                self.assertEqual(
                    json.loads(store.read_text(encoding="utf-8"))["packages"], [])
                # The second instance still holds its pre-clear package list.
                # Its save must not bring the cleared entries back.
                second.save()
                self.assertEqual(
                    json.loads(store.read_text(encoding="utf-8"))["packages"], [])
            finally:
                first.stop()
                second.stop()

    def test_interrupted_replace_keeps_the_previous_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            store.write_text(json.dumps({
                "version": 1,
                "packages": [{
                    "key": "seed",
                    "name": "Seed package",
                    "links": [{"url": "https://example.com/seed.bin",
                               "name": "seed.bin"}],
                }],
            }), encoding="utf-8")
            original = store.read_text(encoding="utf-8")
            grabber = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            with mock.patch("jdlite.store.os.replace",
                            side_effect=OSError("interrupted")):
                grabber.save()
            self.assertEqual(store.read_text(encoding="utf-8"), original)
            grabber.stop()

    def test_cookie_bearing_file_loads_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            store.write_text(json.dumps({
                "version": 1,
                "packages": [{
                    "key": "pkg",
                    "name": "Package",
                    "links": [{
                        "url": "https://example.com/video.mp4",
                        "meta": {
                            "cookies": [{"name": "sid", "value": "secret"}],
                            "headers": {"Cookie": "sid=secret", "X-Test": "ok"},
                        },
                    }],
                }],
            }), encoding="utf-8")
            grabber = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            try:
                self.assertEqual(grabber.link_count(), 1)
                self.assertEqual(
                    grabber.packages[0].links[0].meta,
                    {"headers": {"X-Test": "ok"}},
                )
            finally:
                grabber.stop()

    def test_corrupt_saved_state_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            store.write_text("{not json", encoding="utf-8")
            grabber = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store,
            )
            try:
                self.assertEqual(grabber.packages, [])
                self.assertEqual(grabber.link_count(), 0)
            finally:
                grabber.stop()


class LinkGrabberViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_saved_view_regex_and_hide_inversion(self):
        colors = apply_theme(self.app, "dark")
        panel = LinkGrabberPanel(colors)
        try:
            package = GrabPackage(
                key="pkg", name="Pkg",
                links=[
                    GrabLink(url="https://example.com/a.pdf", name="a.pdf"),
                    GrabLink(url="https://example.com/b.txt", name="b.txt"),
                ],
            )
            panel.rebuild([package])
            panel.set_views([{"name": "PDFs", "pattern": r"[.]pdf$", "regex": True}])
            panel.view_box.setCurrentIndex(1)
            self.assertEqual(panel.filter.text(), r"[.]pdf$")
            self.assertTrue(panel.regex.isChecked())
            row = panel.tree.topLevelItem(0)
            children = {row.child(i).text(0): row.child(i)
                        for i in range(row.childCount())}
            self.assertFalse(children["a.pdf"].isHidden())
            self.assertTrue(children["b.txt"].isHidden())

            panel.hide_matches.setChecked(True)
            self.assertTrue(children["a.pdf"].isHidden())
            self.assertFalse(children["b.txt"].isHidden())

            panel.hide_matches.setChecked(False)
            panel.filter.setText("Pkg")
            panel.hide_matches.setChecked(True)
            self.assertTrue(row.isHidden())
            self.assertTrue(children["a.pdf"].isHidden())
            self.assertTrue(children["b.txt"].isHidden())

            panel.view_box.setCurrentIndex(0)
            self.assertEqual(panel.filter.text(), "")
            self.assertFalse(row.isHidden())
            self.assertFalse(children["a.pdf"].isHidden())
            self.assertFalse(children["b.txt"].isHidden())
        finally:
            panel.deleteLater()

    def test_context_menu_has_folder_submenu_for_link_and_package_selections(self):
        colors = apply_theme(self.app, "dark")
        panel = LinkGrabberPanel(colors)
        try:
            a = GrabLink(url="https://example.com/a.pdf", name="a.pdf")
            b = GrabLink(url="https://example.com/b.txt", name="b.txt")
            c = GrabLink(url="https://example.com/c.zip", name="c.zip")
            first = GrabPackage(key="first", name="First", links=[a, b])
            second = GrabPackage(key="second", name="Second", links=[c])
            panel.rebuild([first, second])
            tree = panel.tree
            seen = []
            panel.folderRequested.connect(
                lambda keys, uids: seen.append(("set", keys, uids)))
            panel.folderClearRequested.connect(
                lambda keys, uids: seen.append(("clear", keys, uids)))

            def open_and_trigger(item, action_text):
                captured = {}

                def choose(menu, *_args, **_kwargs):
                    captured["menu"] = menu

                with mock.patch.object(QMenu, "exec", choose):
                    tree._show_menu(tree.visualItemRect(item).center())
                menu = captured["menu"]
                submenus = [action.menu() for action in menu.actions()
                            if action.menu() is not None]
                self.assertEqual(len(submenus), 1)
                labels = {action.text(): action
                          for action in submenus[0].actions()}
                self.assertIn("Set download folder…", labels)
                self.assertIn("Clear download folder", labels)
                labels[action_text].trigger()

            a_item = tree._items[a.uid]
            c_item = tree._items[c.uid]
            pkg_first = tree._package_items["first"]
            pkg_second = tree._package_items["second"]

            # Right-clicking an unselected link selects it and offers the submenu.
            tree.clearSelection()
            open_and_trigger(a_item, "Set download folder…")
            self.assertEqual(seen[-1], ("set", [], [a.uid]))

            tree.clearSelection()
            c_item.setSelected(True)
            open_and_trigger(c_item, "Clear download folder")
            self.assertEqual(seen[-1], ("clear", [], [c.uid]))

            # Multiple link rows in different packages stay a link selection.
            tree.clearSelection()
            a_item.setSelected(True)
            c_item.setSelected(True)
            open_and_trigger(a_item, "Set download folder…")
            self.assertEqual(seen[-1], ("set", [], sorted([a.uid, c.uid])))

            # Multiple package rows apply to every package and its links.
            tree.clearSelection()
            pkg_first.setSelected(True)
            pkg_second.setSelected(True)
            open_and_trigger(pkg_first, "Clear download folder")
            action, keys, uids = seen[-1]
            self.assertEqual(action, "clear")
            self.assertEqual(sorted(keys), ["first", "second"])
            self.assertEqual(uids, sorted([a.uid, b.uid, c.uid]))
        finally:
            panel.deleteLater()


class LinkGrabberFilterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_permanent_filter_and_restore(self):
        colors = apply_theme(self.app, "dark")
        panel = LinkGrabberPanel(colors)
        try:
            pdf = GrabLink(url="https://example.com/a.pdf", name="a.pdf")
            text = GrabLink(url="https://example.com/b.txt", name="b.txt")
            package = GrabPackage(key="pkg", name="Pkg", links=[pdf, text])
            panel.rebuild([package])
            panel.set_filters([{"name": "No text", "pattern": r"[.]txt$",
                                "regex": True, "enabled": True}])
            row = panel.tree.topLevelItem(0)
            children = {row.child(i).text(0): row.child(i)
                        for i in range(row.childCount())}
            self.assertFalse(children["a.pdf"].isHidden())
            self.assertTrue(children["b.txt"].isHidden())
            self.assertIn("Show filtered (1)", panel.show_filtered.text())
            self.assertEqual(panel.filtered_uids(), {text.uid})
            self.assertEqual(panel.visible_uids(), {pdf.uid})
            self.assertEqual(panel.movable_uids({pdf.uid, text.uid}), {pdf.uid})

            panel.show_filtered.setChecked(True)
            self.assertFalse(children["a.pdf"].isHidden())
            self.assertFalse(children["b.txt"].isHidden())
            self.assertEqual(panel.visible_uids(), {pdf.uid, text.uid})
            self.assertEqual(panel.movable_uids({pdf.uid, text.uid}), {pdf.uid, text.uid})

            panel.show_filtered.setChecked(False)
            self.assertTrue(children["b.txt"].isHidden())
            self.assertEqual(panel.visible_uids(), {pdf.uid})

            panel.show_filtered.setChecked(True)
            panel.set_filters([])
            self.assertFalse(panel.show_filtered.isChecked())
            self.assertFalse(panel.show_filtered.isEnabled())
            self.assertFalse(children["b.txt"].isHidden())
        finally:
            panel.deleteLater()


class LinkGrabberManualMoveFilterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_show_filtered_restores_manual_move(self):
        colors = apply_theme(self.app, "dark")
        panel = LinkGrabberPanel(colors)
        try:
            pdf = GrabLink(url="https://example.com/a.pdf", name="a.pdf")
            text = GrabLink(url="https://example.com/b.txt", name="b.txt")
            panel.rebuild([GrabPackage(key="pkg", name="Pkg", links=[pdf, text])])
            panel.set_filters([{"name": "No text", "pattern": r"[.]txt$",
                                "regex": True, "enabled": True}])
            self.assertEqual(panel.movable_uids({pdf.uid, text.uid}), {pdf.uid})
            panel.show_filtered.setChecked(True)
            self.assertEqual(panel.movable_uids({pdf.uid, text.uid}), {pdf.uid, text.uid})
        finally:
            panel.deleteLater()


class ManagerFeatureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _manager(self, tmp: str, settings: Settings | None = None) -> DownloadManager:
        settings = settings or Settings(download_dir=tmp)
        return DownloadManager(
            settings, AccountStore(Path(tmp) / "accounts.json"), StatsTracker(),
        )

    def test_packagizer_applied_when_moving_to_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(download_dir=tmp)
            settings.packagizer_rules = [{
                "enabled": True,
                "name": "Archive rule",
                "url_pattern": r"/files/",
                "filename_pattern": r"^(.+)\.bin$",
                "rename": r"\1-renamed.bin",
                "package_name": "Archive",
                "folder": "Archive/2026",
                "comment": "from rule",
            }]
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp, settings)
                try:
                    package, added, uids = manager.add_from_grab(
                        "Original",
                        [{"url": "https://example.com/files/a.bin", "name": "a.bin",
                          "host": "example.com"}],
                    )
                    self.assertEqual(added, 1)
                    self.assertEqual(package.name, "Archive")
                    self.assertEqual(package.folder, "Archive/2026")
                    self.assertEqual(package.comment, "from rule")
                    link = manager.lookup(uids[0])[1]
                    self.assertEqual(link.name, "a-renamed.bin")
                    self.assertEqual(Path(link.path),
                                     Path(tmp) / "Archive" / "2026" / "a-renamed.bin")
                finally:
                    manager.shutdown()

    def test_rename_queued_link_moves_its_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")
                    link = manager.add_link(package, url="https://example.com/old.bin",
                                            name="old.bin")
                    old_path = link.path
                    self.assertTrue(manager.rename_link(link.uid, "new.bin"))
                    self.assertEqual(link.name, "new.bin")
                    self.assertEqual(Path(link.path), Path(tmp) / "Pkg" / "new.bin")
                    self.assertNotIn(old_path, manager._taken_paths)

                    link.state = State.ACTIVE
                    self.assertFalse(manager.rename_link(link.uid, "later.bin"))
                finally:
                    manager.shutdown()

    def test_same_name_different_folders_stay_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    first, _, first_uids = manager.add_from_grab(
                        "Same", [{"url": "https://example.com/a.bin", "name": "a.bin"}],
                        folder="A")
                    second, _, second_uids = manager.add_from_grab(
                        "Same", [{"url": "https://example.com/b.bin", "name": "b.bin"}],
                        folder="B")
                    self.assertIsNot(first, second)
                    self.assertEqual(len(manager.packages), 2)
                    self.assertEqual(Path(manager.lookup(first_uids[0])[1].path),
                                     Path(tmp) / "A" / "a.bin")
                    self.assertEqual(Path(manager.lookup(second_uids[0])[1].path),
                                     Path(tmp) / "B" / "b.bin")
                finally:
                    manager.shutdown()

    def test_relative_folder_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    with self.assertLogs("jdlite.manager", level="WARNING"):
                        package, _, uids = manager.add_from_grab(
                            "Pkg", [{"url": "https://example.com/a.bin", "name": "a.bin"}],
                            folder="../escape")
                        expanded, _, expanded_uids = manager.add_from_grab(
                            "Pkg2", [{"url": "https://example.com/b.bin", "name": "b.bin"}],
                            folder="~/../../escape")
                    self.assertEqual(package.folder, "")
                    self.assertEqual(expanded.folder, "")
                    self.assertEqual(Path(manager.lookup(uids[0])[1].path),
                                     Path(tmp) / "Pkg" / "a.bin")
                    self.assertEqual(Path(manager.lookup(expanded_uids[0])[1].path),
                                     Path(tmp) / "Pkg2" / "b.bin")
                finally:
                    manager.shutdown()

    def test_folder_normalization_rejects_every_traversal_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    variants = [
                        "../escape",
                        "nested/../../escape",
                        "..",
                        "a/..",
                        "~/../../escape",
                        "~/../escape",
                        "~nosuchuser/../../escape",
                        str(Path(tmp) / "absolute" / ".." / "escape"),
                    ]
                    with self.assertLogs("jdlite.manager", level="WARNING"):
                        for index, folder in enumerate(variants):
                            package = manager.add_package(f"Reject{index}", folder=folder)
                            self.assertEqual(package.folder, "", folder)
                            link = manager.add_link(
                                package, url=f"https://example.com/reject{index}.bin",
                                name=f"reject{index}.bin")
                            self.assertEqual(Path(link.path).parent,
                                             Path(tmp) / f"Reject{index}", folder)

                    absolute = Path(tmp) / "absolute" / "nested"
                    package = manager.add_package("Absolute", folder=str(absolute))
                    self.assertEqual(package.folder, str(absolute))
                    link = manager.add_link(
                        package, url="https://example.com/absolute.bin", name="absolute.bin")
                    self.assertEqual(Path(link.path), absolute / "absolute.bin")

                    package = manager.add_package("Relative", folder="nested/2026")
                    link = manager.add_link(
                        package, url="https://example.com/relative.bin", name="relative.bin")
                    self.assertEqual(Path(link.path),
                                     Path(tmp) / "nested" / "2026" / "relative.bin")
                finally:
                    manager.shutdown()

    def test_rename_ytdlp_sidecar_variants_and_clean_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")

                    def sidecar_for(base: Path, kind: str) -> Path:
                        if kind == "format-part":
                            name = (base.stem + ".f137" + base.suffix + ".part"
                                    if base.suffix else base.name + ".f137.mp4.part")
                        elif kind == "format-ytdl":
                            name = (base.stem + ".f137" + base.suffix + ".ytdl"
                                    if base.suffix else base.name + ".f137.mp4.ytdl")
                        elif kind == "direct-part":
                            name = base.name + ".part"
                        elif kind == "direct-ytdl":
                            name = base.name + ".ytdl"
                        elif kind == "completed-format":
                            name = base.stem + ".f137" + (base.suffix or ".mp4")
                        elif kind == "completed-hls":
                            name = base.stem + ".fhls-720p" + (base.suffix or ".mp4")
                        elif kind == "completed-suffixed":
                            name = base.stem + ".f137-0" + (base.suffix or ".mp4")
                        else:
                            name = base.name + ".part.json"
                        return base.with_name(name)

                    cases = [
                        ("movie.mp4", "format-part"),
                        ("movie.mp4", "format-ytdl"),
                        ("movie.mp4", "direct-part"),
                        ("movie.mp4", "direct-ytdl"),
                        ("movie.mp4", "part-json"),
                        ("video", "format-part"),
                        ("video", "direct-ytdl"),
                        ("movie.mp4", "completed-format"),
                        ("video", "completed-format"),
                        ("movie.mp4", "completed-hls"),
                        ("movie.mp4", "completed-suffixed"),
                    ]
                    for index, (name, kind) in enumerate(cases):
                        link = manager.add_link(
                            package, url=f"https://example.com/sidecar{index}",
                            name=name, engine="ytdlp")
                        sidecar = sidecar_for(Path(link.path), kind)
                        sidecar.parent.mkdir(parents=True, exist_ok=True)
                        sidecar.write_bytes(b"partial")
                        link.state = State.FAILED
                        with self.subTest(name=name, kind=kind):
                            self.assertFalse(manager.rename_link(
                                link.uid, f"renamed{index}.mp4"))
                            self.assertEqual(link.name, name)
                            self.assertTrue(sidecar.exists())
                            manager.remove_links([link.uid], delete_files=True)
                            self.assertFalse(sidecar.exists())

                    multi = manager.add_link(
                        package, url="https://example.com/multi",
                        name="multi.mp4", engine="ytdlp")
                    base = Path(multi.path)
                    completed = [
                        base.with_name(base.stem + ".f137.mp4"),
                        base.with_name(base.stem + ".f140.m4a"),
                    ]
                    for path in completed:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(b"format")
                    multi.state = State.FAILED
                    self.assertFalse(manager.rename_link(multi.uid, "multi-renamed.mp4"))
                    self.assertEqual(multi.name, "multi.mp4")
                    manager.remove_links([multi.uid], delete_files=True)
                    self.assertFalse(any(path.exists() for path in completed))

                    clean = manager.add_link(
                        package, url="https://example.com/clean",
                        name="clean.mp4", engine="ytdlp")
                    old_path = clean.path
                    self.assertTrue(manager.rename_link(clean.uid, "clean-renamed.mp4"))
                    self.assertEqual(clean.name, "clean-renamed.mp4")
                    self.assertEqual(Path(clean.path),
                                     Path(tmp) / "Pkg" / "clean-renamed.mp4")
                    self.assertNotIn(old_path, manager._taken_paths)
                finally:
                    manager.shutdown()

    def _assert_completed_stream_guard(self, artifact_name: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")
                    link = manager.add_link(
                        package, url="https://example.com/format",
                        name="movie.mp4", engine="ytdlp")
                    base = Path(link.path)
                    artifact = base.with_name(artifact_name)
                    artifact.parent.mkdir(parents=True, exist_ok=True)
                    artifact.write_bytes(b"completed format")
                    link.state = State.FAILED
                    self.assertFalse(manager.rename_link(link.uid, "renamed.mp4"))
                    self.assertEqual(link.name, "movie.mp4")
                    self.assertTrue(artifact.exists())
                    self.assertFalse(base.with_name("renamed.mp4").exists())
                    manager.remove_links([link.uid], delete_files=True)
                    self.assertFalse(artifact.exists())
                finally:
                    manager.shutdown()

    def test_rename_refuses_hls_completed_stream_and_delete_removes_it(self):
        self._assert_completed_stream_guard("movie.fhls-720p.mp4")

    def test_rename_refuses_ambiguous_numeric_completed_stream_and_delete_removes_it(self):
        self._assert_completed_stream_guard("movie.f137-0.mp4")

    def test_completed_stream_predicate_covers_documented_families(self):
        valid = [
            "movie.f137.mp4",
            "movie.f137-0.m4a",
            "movie.fhls-720p.mp4",
            "movie.fhls-1080p60.mp4",
            "movie.fdash-video.m4a",
            "movie.fhttp-720p.mp4",
            "movie.fhttps-1080p.mp4",
            "movie.fm3u8-720p.mp4",
            "movie.fmp4-720p.mp4",
            "movie.fwebm-720p.webm",
        ]
        invalid = [
            "movie.mp4",
            "movie.final.mp4",
            "movie.fhls-notes.mp4",
            "movie.f137x.mp4",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in valid + invalid:
                (root / name).write_bytes(b"fixture")
            found = {path.name for path in completed_streams(root / "movie.mp4")}
            self.assertEqual(found, set(valid))

            for name in ("report.mp4", "report.final.mp4", "report.fhls-notes.mp4"):
                (root / name).write_bytes(b"fixture")
            self.assertEqual(completed_streams(root / "report.mp4"), [])

    def test_ordinary_similar_files_remain_renamable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")
                    report = manager.add_link(
                        package, url="https://example.com/report",
                        name="report.mp4", engine="ytdlp")
                    report_base = Path(report.path)
                    ordinary = report_base.with_name("report.final.mp4")
                    ordinary.parent.mkdir(parents=True, exist_ok=True)
                    ordinary.write_bytes(b"ordinary file")
                    self.assertTrue(manager.rename_link(report.uid, "report-renamed.mp4"))
                    self.assertEqual(report.name, "report-renamed.mp4")
                    self.assertTrue(ordinary.exists())

                    movie = manager.add_link(
                        package, url="https://example.com/movie",
                        name="movie.mp4", engine="ytdlp")
                    movie_path = Path(movie.path)
                    movie_path.parent.mkdir(parents=True, exist_ok=True)
                    movie_path.write_bytes(b"ordinary file")
                    self.assertTrue(manager.rename_link(movie.uid, "movie-renamed.mp4"))
                    self.assertEqual(movie.name, "movie-renamed.mp4")
                    self.assertTrue(movie_path.exists())
                finally:
                    manager.shutdown()

    def test_rename_refuses_format_specific_ytdlp_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")
                    link = manager.add_link(package, url="https://example.com/movie",
                                            name="movie.mp4", engine="ytdlp")
                    base = Path(link.path)
                    sidecar = base.with_name(base.stem + ".f137" + base.suffix + ".part")
                    sidecar.parent.mkdir(parents=True, exist_ok=True)
                    sidecar.write_bytes(b"partial")
                    link.state = State.FAILED
                    self.assertFalse(manager.rename_link(link.uid, "renamed.mp4"))
                    self.assertEqual(link.name, "movie.mp4")
                    manager.remove_links([link.uid], delete_files=True)
                    self.assertFalse(sidecar.exists())
                finally:
                    manager.shutdown()

    def test_rename_refuses_ytdlp_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")
                    link = manager.add_link(package, url="https://example.com/video",
                                            name="video", engine="ytdlp")
                    sidecar = Path(link.path + ".mp4.part")
                    sidecar.parent.mkdir(parents=True, exist_ok=True)
                    sidecar.write_bytes(b"partial")
                    link.state = State.FAILED
                    self.assertFalse(manager.rename_link(link.uid, "renamed"))
                    self.assertEqual(link.name, "video")
                finally:
                    manager.shutdown()



class WindowFeatureIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @contextmanager
    def _window(self, tmp: str, settings: Settings | None = None,
                grabber_store: Path | None = None):
        settings = settings or Settings(download_dir=tmp)
        settings.tray_enabled = False
        settings.clipboard_monitor = False
        settings.notify = False
        settings.clipboard_auto_start = False
        settings.auto_start = False
        colors = apply_theme(self.app, "dark")
        with mock.patch.object(DownloadManager, "_store_path",
                               return_value=Path(tmp) / "downloads.json"), \
                mock.patch("jdlite.ui.mainwindow.save_settings"):
            manager = DownloadManager(
                settings, AccountStore(Path(tmp) / "accounts.json"), StatsTracker())
            grabber = LinkGrabber(
                settings, AccountStore(Path(tmp) / "accounts.json"),
                store_path=grabber_store)
            scheduler = Scheduler(ScheduleStore(Path(tmp) / "schedule.json"))
            window = MainWindow(settings, AccountStore(Path(tmp) / "accounts.json"),
                                StatsTracker(), manager, grabber, scheduler, colors)
            try:
                yield window, manager, grabber
            finally:
                window._really_quit = True
                window.close()
                window._ui_timer.stop()
                manager.shutdown()
                grabber.stop()
                scheduler._timer.stop()
                window.deleteLater()
                self.app.processEvents()

    def _wait_for_grabber_url(self, grabber, url: str) -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.app.processEvents()
            if not grabber.busy and url in grabber.urls():
                return
            QTest.qWait(50)
        self.fail(f"LinkGrabber did not receive {url}")

    def _wait_for_grabber_idle(self, grabber) -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.app.processEvents()
            if not grabber.busy:
                return
            QTest.qWait(50)
        self.fail("LinkGrabber did not finish")

    def test_add_container_button_loads_a_selected_pls_file(self):
        payload = b"container payload"
        with tempfile.TemporaryDirectory() as tmp, LocalServer(payload) as server:
            container = Path(tmp) / "links.pls"
            target = server.url("/file.bin")
            container.write_text(f"{target}\n", encoding="utf-8")
            with self._window(tmp) as (window, _manager, grabber):
                with mock.patch(
                    "jdlite.ui.grabbview.QFileDialog.getOpenFileName",
                    return_value=(str(container), ""),
                ) as picker:
                    window.grabber_page.container_button.click()
                self.assertIn("*.pls", picker.call_args.args[3])

                self._wait_for_grabber_url(grabber, target)
                self.assertEqual(
                    [link.url for package in grabber.packages
                     for link in package.links].count(target),
                    1,
                )

    def test_file_menu_add_container_loads_a_selected_file(self):
        payload = b"menu container payload"
        with tempfile.TemporaryDirectory() as tmp, LocalServer(payload) as server:
            container = Path(tmp) / "links.txt"
            target = server.url("/file.bin")
            container.write_text(f"{target}\n", encoding="utf-8")
            with self._window(tmp) as (window, _manager, grabber):
                action = next(
                    action for action in window.findChildren(QAction)
                    if action.text() == "Add container file…")
                with mock.patch(
                    "jdlite.ui.mainwindow.QFileDialog.getOpenFileName",
                    return_value=(str(container), ""),
                ) as picker:
                    action.trigger()
                self.assertIn("*.pls", picker.call_args.args[3])

                self._wait_for_grabber_url(grabber, target)

    def test_add_container_cancel_does_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, _manager, grabber):
                with mock.patch(
                    "jdlite.ui.grabbview.QFileDialog.getOpenFileName",
                    return_value=("", ""),
                ):
                    window.grabber_page.container_button.click()
                self.assertFalse(grabber.busy)
                self.assertEqual(grabber.packages, [])

    def test_add_empty_container_reports_no_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            container = Path(tmp) / "empty.txt"
            container.write_text("", encoding="utf-8")
            with self._window(tmp) as (window, _manager, grabber):
                with mock.patch(
                    "jdlite.ui.grabbview.QFileDialog.getOpenFileName",
                    return_value=(str(container), ""),
                ):
                    window.grabber_page.container_button.click()
                self._wait_for_grabber_idle(grabber)
                self.assertEqual(grabber.packages, [])
                status = window.grabber_page.status.text()
                self.assertIn("No links found in empty.txt", status)
                self.assertNotIn("No downloadable links", status)

    def test_add_unreadable_container_reports_the_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            container = Path(tmp) / "blocked.txt"
            container.write_text("https://example.com/file.bin\n", encoding="utf-8")
            container.chmod(0)
            try:
                if os.access(container, os.R_OK):
                    self.skipTest("cannot make a file unreadable for this user")
                with self._window(tmp) as (window, _manager, grabber):
                    with mock.patch(
                        "jdlite.ui.grabbview.QFileDialog.getOpenFileName",
                        return_value=(str(container), ""),
                    ):
                        window.grabber_page.container_button.click()
                    self._wait_for_grabber_idle(grabber)
                    self.assertEqual(grabber.packages, [])
                    status = window.grabber_page.status.text()
                    self.assertIn("Could not read blocked.txt", status)
                    self.assertNotIn("No downloadable links", status)
            finally:
                container.chmod(0o600)

    def test_superseded_run_still_drops_its_empty_package(self):
        class FakeAnalyzer:
            def __init__(self, *_args, **_kwargs):
                pass

            def stop(self):
                pass

            def run(self, _urls):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            grabber = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"))
            try:
                grabber._run = 1
                grabber._busy = True
                grabber._events.put(("package", {
                    "run": 1, "key": "old", "name": "Old"}))
                grabber._drain()
                self.assertIn("old", [package.key for package in grabber.packages])

                with mock.patch("jdlite.grabber.Analyzer", FakeAnalyzer):
                    grabber._start(["https://example.com/next"])
                grabber._events.put(("done", {"run": 1, "text": ""}))
                grabber._drain()

                self.assertNotIn("old",
                                 [package.key for package in grabber.packages])
            finally:
                grabber.stop()

    def test_restored_grabber_is_visible_at_window_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            settings = Settings(download_dir=tmp)
            seed = LinkGrabber(
                settings, AccountStore(Path(tmp) / "accounts.json"),
                store_path=store)
            try:
                package = GrabPackage(
                    key="saved", name="Saved package",
                    links=[GrabLink(url="https://example.com/saved.zip",
                                    name="saved.zip")],
                )
                seed.packages = [package]
                seed._by_key = {package.key: package}
                seed.save()
            finally:
                seed.stop()

            with self._window(tmp, grabber_store=store) as (window, _manager, grabber):
                self.assertEqual(grabber.link_count(), 1)
                self.assertEqual(window.tabs.tabText(1), "LinkGrabber (1)")
                self.assertEqual(window.grabber_page.tree.topLevelItemCount(), 1)
                self.assertIn("Saved package",
                              window.grabber_page.tree.topLevelItem(0).text(0))

    def test_window_close_flushes_new_grab(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "grabber.json"
            with self._window(tmp, grabber_store=store) as (window, _manager, grabber):
                package = GrabPackage(
                    key="closing", name="Closing",
                    links=[GrabLink(url="https://example.com/closing.zip",
                                    name="closing.zip")],
                )
                grabber.packages = [package]
                grabber._by_key = {package.key: package}
                grabber.changed.emit()
                self.assertFalse(store.exists())

            self.assertTrue(store.exists())
            reloaded = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=store)
            try:
                self.assertEqual(reloaded.link_count(), 1)
                self.assertEqual(reloaded.packages[0].name, "Closing")
            finally:
                reloaded.stop()

    def test_auto_move_from_finished_clipboard_analysis_respects_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                window.settings.clipboard_auto_start = True
                panel = window.grabber_page
                panel.set_filters([{"name": "No text", "pattern": r"[.]txt$",
                                    "regex": True, "enabled": True}])

                grabber._run += 1
                run = grabber._run
                grabber._busy = True
                grabber._events.put(("link", {
                    "run": run, "key": "clip",
                    "candidate": Candidate.make("https://example.com/a.pdf"),
                }))
                grabber._events.put(("link", {
                    "run": run, "key": "clip",
                    "candidate": Candidate.make("https://example.com/b.txt"),
                }))
                grabber._drain()
                self.assertTrue(panel.show_filtered.isEnabled())
                panel.show_filtered.setChecked(True)
                grabber._events.put(("done", {"run": run, "text": ""}))
                grabber._drain()

                moved = {link.name for _package, link in manager.iter_links()}
                remaining = {link.name for package in grabber.packages
                             for link in package.links}
                self.assertEqual(moved, {"a.pdf"})
                self.assertEqual(remaining, {"b.txt"})

                # A manual move may use Show filtered; the automatic move above
                # must still have withheld the filtered link.
                window._move_grabbed()
                moved = {link.name for _package, link in manager.iter_links()}
                self.assertEqual(moved, {"a.pdf", "b.txt"})

    def _mixed_grab(self, window, grabber, links):
        package = GrabPackage(key="mixed", name="Mixed", links=links)
        grabber.packages = [package]
        grabber._by_key = {"mixed": package}
        grabber.last_added_uids = [link.uid for link in links]
        grabber._busy = False
        window.grabber_page.rebuild([package])
        return package

    def _names(self, manager) -> set[str]:
        return {link.name for _package, link in manager.iter_links()}

    def test_auto_move_allowlist_through_real_grabber_event_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                window.settings.clipboard_auto_start = True
                window.settings.auto_move_extensions = ["mp4", "pdf"]
                grabber._run += 1
                run = grabber._run
                grabber._busy = True
                grabber._events.put(("package", {
                    "run": run, "key": "mixed", "name": "Mixed"}))
                for url in ("https://example.com/movie.MP4?token=1",
                            "https://example.com/doc.pdf",
                            "https://example.com/archive.zip",
                            "https://example.com/notes.txt"):
                    grabber._events.put(("link", {
                        "run": run, "key": "mixed",
                        "candidate": Candidate.make(url),
                    }))
                grabber._drain()
                grabber._events.put(("done", {"run": run, "text": ""}))
                grabber._drain()

                self.assertEqual(self._names(manager),
                                 {"movie.MP4", "doc.pdf"})
                self.assertEqual(
                    {link.name for package in grabber.packages
                     for link in package.links},
                    {"archive.zip", "notes.txt"})

    def test_auto_move_allowlist_moves_only_matching_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                mp4 = GrabLink(url="https://example.com/movie.mp4",
                               name="movie.mp4", host="example.com")
                pdf = GrabLink(url="https://example.com/doc.pdf",
                               name="doc.pdf", host="example.com")
                archive = GrabLink(url="https://example.com/archive.zip",
                                   name="archive.zip", host="example.com")
                notes = GrabLink(url="https://example.com/notes.txt",
                                 name="notes.txt", host="example.com")
                self._mixed_grab(window, grabber, [mp4, pdf, archive, notes])
                window.settings.clipboard_auto_start = True
                window.settings.auto_move_extensions = ["mp4", "pdf"]

                window._on_grab_finished(1)

                self.assertEqual(self._names(manager), {"movie.mp4", "doc.pdf"})
                self.assertEqual(
                    {link.name for package in grabber.packages
                     for link in package.links},
                    {"archive.zip", "notes.txt"})
                self.assertEqual(
                    window.grabber_page.visible_uids(), {archive.uid, notes.uid})

                # Non-matching files stay manually movable.
                window._move_grabbed({archive.uid})
                self.assertEqual(self._names(manager),
                                 {"movie.mp4", "doc.pdf", "archive.zip"})
                self.assertEqual(
                    {link.name for package in grabber.packages
                     for link in package.links},
                    {"notes.txt"})

    def test_auto_move_allowlist_is_case_insensitive_and_handles_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                upper_mp4 = GrabLink(
                    url="https://example.com/MOVIE.MP4?token=1",
                    name="MOVIE.MP4", host="example.com")
                upper_pdf = GrabLink(
                    url="https://example.com/Report.PDF?token=2",
                    name="Report.PDF", host="example.com")
                upper_txt = GrabLink(
                    url="https://example.com/notes.TXT?token=3",
                    name="notes.TXT", host="example.com")
                # The display name is extensionless; the URL path supplies the
                # extension after the query string.
                query_pdf = GrabLink(
                    url="https://example.com/files/clip.PDF?token=4",
                    name="download", host="example.com")
                extensionless = GrabLink(
                    url="https://example.com/download", name="README",
                    host="example.com")
                self._mixed_grab(
                    window, grabber,
                    [upper_mp4, upper_pdf, upper_txt, query_pdf, extensionless])
                window.settings.clipboard_auto_start = True
                window.settings.auto_move_extensions = ["mp4", "pdf"]

                window._on_grab_finished(1)

                self.assertEqual(
                    self._names(manager),
                    {"MOVIE.MP4", "Report.PDF", "download"})
                self.assertEqual(
                    {link.name for package in grabber.packages
                     for link in package.links},
                    {"notes.TXT", "README"})

    def test_auto_move_allowlist_no_match_keeps_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                links = [
                    GrabLink(url="https://example.com/a.mp4", name="a.mp4",
                             host="example.com"),
                    GrabLink(url="https://example.com/b.pdf", name="b.pdf",
                             host="example.com"),
                    GrabLink(url="https://example.com/c.zip", name="c.zip",
                             host="example.com"),
                ]
                self._mixed_grab(window, grabber, links)
                window.settings.clipboard_auto_start = True
                window.settings.auto_move_extensions = ["exe"]

                window._on_grab_finished(1)

                self.assertEqual(self._names(manager), set())
                self.assertEqual(
                    {link.name for package in grabber.packages
                     for link in package.links},
                    {"a.mp4", "b.pdf", "c.zip"})
                self.assertEqual(window.grabber_page.visible_uids(),
                                 {link.uid for link in links})

    def test_auto_move_empty_allowlist_keeps_move_all_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                links = [
                    GrabLink(url="https://example.com/a.mp4", name="a.mp4",
                             host="example.com"),
                    GrabLink(url="https://example.com/b.pdf", name="b.pdf",
                             host="example.com"),
                    GrabLink(url="https://example.com/c.zip", name="c.zip",
                             host="example.com"),
                ]
                self._mixed_grab(window, grabber, links)
                window.settings.clipboard_auto_start = True
                window.settings.auto_move_extensions = []

                window._on_grab_finished(1)

                self.assertEqual(self._names(manager),
                                 {"a.mp4", "b.pdf", "c.zip"})
                self.assertEqual(grabber.packages, [])

    def test_auto_move_invalid_allowlist_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                mp4 = GrabLink(url="https://example.com/a.mp4", name="a.mp4",
                               host="example.com")
                notes = GrabLink(url="https://example.com/a.txt",
                                 name="a.txt", host="example.com")
                self._mixed_grab(window, grabber, [mp4, notes])
                window.settings.clipboard_auto_start = True
                window.settings.auto_move_extensions = []
                window.settings.auto_move_extensions_raw = "!"

                window._on_grab_finished(1)

                self.assertEqual(self._names(manager), set())
                self.assertEqual(
                    {link.name for package in grabber.packages
                     for link in package.links},
                    {"a.mp4", "a.txt"})

    def test_auto_move_allowlist_still_respects_permanent_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                mp4 = GrabLink(url="https://example.com/a.mp4", name="a.mp4",
                               host="example.com")
                archive = GrabLink(url="https://example.com/a.zip",
                                   name="a.zip", host="example.com")
                notes = GrabLink(url="https://example.com/a.txt",
                                 name="a.txt", host="example.com")
                self._mixed_grab(window, grabber, [mp4, archive, notes])
                window.grabber_page.set_filters([{
                    "name": "No zip", "pattern": r"[.]zip$",
                    "regex": True, "enabled": True}])
                window.grabber_page.show_filtered.setChecked(True)
                window.settings.clipboard_auto_start = True
                window.settings.auto_move_extensions = ["mp4", "zip"]

                window._on_grab_finished(1)

                self.assertEqual(self._names(manager), {"a.mp4"})
                self.assertEqual(
                    {link.name for package in grabber.packages
                     for link in package.links},
                    {"a.zip", "a.txt"})

    def test_auto_move_allowlist_setting_is_visible_in_settings_dialog(self):
        from jdlite.ui.settings_dialog import SettingsDialog

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(download_dir=tmp)
            settings.auto_move_extensions = ["mp4", "pdf"]
            dialog = SettingsDialog(settings, apply_theme(self.app, "dark"))
            try:
                self.assertEqual(dialog.auto_move_extensions.text(), "mp4, pdf")
                dialog.auto_move_extensions.setText("MOVIE, .PDF, movie")
                dialog.accept()
                self.assertEqual(dialog.updated.auto_move_extensions,
                                 ["movie", "pdf"])

                dialog.auto_move_extensions.setText("mp4, bad/type")
                dialog.accept()
                self.assertIn("Invalid extension",
                              dialog.auto_move_extensions_error.text())
                self.assertEqual(dialog.updated.auto_move_extensions,
                                 ["movie", "pdf"])
            finally:
                dialog.deleteLater()

    def test_settings_dialog_can_clear_an_invalid_saved_allowlist(self):
        from jdlite.ui.settings_dialog import SettingsDialog

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(download_dir=tmp,
                                auto_move_extensions="mp4/bad")
            dialog = SettingsDialog(settings, apply_theme(self.app, "dark"))
            try:
                self.assertIn("could not be parsed",
                              dialog.auto_move_extensions_error.text())
                dialog.auto_move_extensions.clear()
                dialog.accept()
                self.assertEqual(dialog.updated.auto_move_extensions, [])
                self.assertIsNone(dialog.updated.auto_move_extensions_raw)
                self.assertFalse(dialog.updated.auto_move_extensions_invalid)
            finally:
                dialog.deleteLater()

    def test_packagizer_applies_at_window_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(download_dir=tmp)
            settings.packagizer_rules = [{
                "enabled": True,
                "name": "Archive rule",
                "filename_pattern": r"^release\.bin$",
                "rename": "release-renamed.bin",
                "package_name": "Archive",
                "folder": "Archive/2026",
                "comment": "from rule",
            }]
            with self._window(tmp, settings) as (window, manager, grabber):
                link = GrabLink(url="https://example.com/release.bin", name="release.bin")
                package = GrabPackage(key="archive", name="Original", links=[link])
                grabber.packages = [package]
                grabber._by_key = {"archive": package}
                window.grabber_page.rebuild([package])

                window._move_grabbed({link.uid})
                downloads = list(manager.iter_links())
                self.assertEqual(len(downloads), 1)
                moved_package, moved_link = downloads[0]
                self.assertEqual(moved_package.name, "Archive")
                self.assertEqual(moved_package.folder, "Archive/2026")
                self.assertEqual(moved_package.comment, "from rule")
                self.assertEqual(moved_link.name, "release-renamed.bin")
                self.assertEqual(Path(moved_link.path),
                                 Path(tmp) / "Archive" / "2026" / "release-renamed.bin")
                self.assertEqual(grabber.packages, [])

    def test_merge_folder_conflict_warns_and_keeps_destinations(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                first = GrabPackage(
                    key="first", name="Same", folder="A",
                    links=[GrabLink(url="https://example.com/a.bin", name="a.bin")],
                )
                second = GrabPackage(
                    key="second", name="Same", folder="B",
                    links=[GrabLink(url="https://example.com/b.bin", name="b.bin")],
                )
                grabber.packages = [first, second]
                grabber._by_key = {"first": first, "second": second}
                window.grabber_page.rebuild([first, second])

                with mock.patch("jdlite.ui.mainwindow.QMessageBox.warning") as warning:
                    window._merge_grab_packages(["first", "second"])
                warning.assert_called_once()
                self.assertIn("different download folders", warning.call_args.args[2])
                self.assertEqual(grabber.packages, [first, second])
                self.assertEqual(len(first.links), 1)
                self.assertEqual(len(second.links), 1)

                window._move_grabbed({first.links[0].uid})
                window._move_grabbed({second.links[0].uid})
                paths = {link.name: Path(link.path)
                         for _package, link in manager.iter_links()}
                self.assertEqual(paths["a.bin"], Path(tmp) / "A" / "a.bin")
                self.assertEqual(paths["b.bin"], Path(tmp) / "B" / "b.bin")

    def test_clipboard_source_wiring_and_explicit_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                window._set_clipboard_monitor(True)
                # The startup singleShot, not __init__, establishes the
                # pre-launch baseline.
                self.assertFalse(window._clipboard_ready)
                window._clipboard_ready = True
                self.assertTrue(window._clipboard_source.enabled)
                window.hide()
                self.assertFalse(window.isActiveWindow())

                with mock.patch.object(window, "_analyze") as analyze:
                    window._clipboard_source.textAvailable.emit(
                        "https://example.com/from-klipper.zip")
                analyze.assert_called_once_with(
                    ["https://example.com/from-klipper.zip"], focus=False)

                # The UI tick drives the source, and disabling the monitor is
                # reflected in the source before the next tick.
                with mock.patch.object(window._clipboard_source, "poll") as poll:
                    window._periodic()
                poll.assert_called_once_with()
                window._set_clipboard_monitor(False)
                self.assertFalse(window._clipboard_source.enabled)

                # Analyze clipboard and Paste both request text from the same
                # source; neither reaches QClipboard directly.
                window._set_clipboard_monitor(True)
                with mock.patch.object(
                        window._clipboard_source, "request_text") as request, \
                        mock.patch.object(window, "_analyze") as analyze:
                    window._analyze_clipboard()
                    request.assert_called_once()
                    request.call_args.args[0](
                        "https://example.com/manual.zip")
                analyze.assert_called_once_with([
                    "https://example.com/manual.zip"])

                with mock.patch.object(
                        window._clipboard_source, "request_text") as request:
                    window.grabber_page.pasteRequested.emit()
                    request.assert_called_once()
                    request.call_args.args[0](
                        "https://example.com/paste.zip")
                self.assertEqual(window.grabber_page.input.toPlainText(),
                                 "https://example.com/paste.zip")

                # The initial clipboard is remembered without analyzing it.
                window._clipboard_ready = False
                with mock.patch.object(window, "_analyze") as analyze:
                    window._on_clipboard_text("https://example.com/old.zip")
                analyze.assert_not_called()
                self.assertEqual(window._clipboard_source.enabled, True)

                # Startup must prime the source without allowing a hidden
                # QClipboard read when no bridge exists.
                with mock.patch.object(
                        window._clipboard_source, "request_text") as request:
                    window._startup_messages()
                request.assert_called_once()
                self.assertFalse(request.call_args.kwargs["allow_qt"])

    def test_late_klipper_changed_signal_after_manual_analyze_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, _manager, _grabber):
                bridge = FakeBridge()
                source = ClipboardSource(
                    enabled=True, bridge_factory=lambda: bridge,
                    rediscover_ticks=1)
                source.textAvailable.connect(window._on_clipboard_text)
                emitted = []
                source.textAvailable.connect(emitted.append)
                window._clipboard_source = source
                window._clipboard_ready = True
                text = "https://example.com/manual.zip"
                try:
                    with mock.patch.object(window, "_analyze") as analyze:
                        window._analyze_clipboard()
                        bridge.finish(text)
                        analyze.assert_called_once_with([text])
                        self.assertEqual(emitted, [])

                        # Klipper emits clipboardHistoryUpdated even when the
                        # same contents are set again.  The source compares the
                        # read with what Analyze consumed and stays silent, so
                        # the late re-delivery never reaches the window.
                        bridge.changed.emit()
                        source.poll()
                        bridge.finish(text)
                        self.assertEqual(emitted, [])
                        analyze.assert_called_once_with([text])

                        # A silent read is not sticky: the next unchanged poll
                        # must stay quiet as well.
                        source.poll()
                        bridge.finish(text)
                        self.assertEqual(emitted, [])
                        analyze.assert_called_once_with([text])
                finally:
                    source.stop()

    def test_paste_then_same_klipper_copy_does_not_analyze(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, _manager, grabber):
                bridge = FakeBridge()
                source = ClipboardSource(
                    enabled=True, bridge_factory=lambda: bridge,
                    rediscover_ticks=1)
                source.textAvailable.connect(window._on_clipboard_text)
                emitted = []
                source.textAvailable.connect(emitted.append)
                window._clipboard_source = source
                window._clipboard_ready = True
                text = "https://example.com/pasted.zip"
                try:
                    with mock.patch.object(window, "_analyze") as analyze:
                        # Paste reads the current text and inserts it.  It is
                        # not a grab, and Paste does not touch the window's
                        # last-seen clipboard value.
                        window._paste_clipboard()
                        bridge.finish(text)
                        self.assertEqual(window.grabber_page.input.toPlainText(),
                                         text)
                        analyze.assert_not_called()

                        # Klipper emits its history signal even when the same
                        # contents are set again.  The source compares the
                        # read, so the pasted URL is not announced or grabbed.
                        bridge.changed.emit()
                        source.poll()
                        bridge.finish(text)
                        self.assertEqual(emitted, [])
                        analyze.assert_not_called()
                        self.assertEqual(grabber.link_count(), 0)

                        # A real change after the paste is still grabbed once.
                        newer = "https://example.com/after-paste.zip"
                        bridge.changed.emit()
                        source.poll()
                        bridge.finish(newer)
                        self.assertEqual(emitted, [newer])
                        analyze.assert_called_once_with([newer], focus=False)
                finally:
                    source.stop()

    def test_paste_with_qt_fallback_does_not_analyze_same_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, _manager, grabber):
                current = {"text": "https://example.com/pasted-qt.zip"}
                source = ClipboardSource(
                    enabled=True,
                    qt_reader=lambda: current["text"],
                    window_active=lambda: True,
                    bridge_factory=lambda: None,
                    rediscover_ticks=1)
                source.textAvailable.connect(window._on_clipboard_text)
                emitted = []
                source.textAvailable.connect(emitted.append)
                window._clipboard_source = source
                window._clipboard_ready = True
                try:
                    with mock.patch.object(window, "_analyze") as analyze:
                        # No Klipper: Paste reads through the active window's
                        # Qt clipboard and inserts the text.
                        window._paste_clipboard()
                        self.assertEqual(
                            window.grabber_page.input.toPlainText(),
                            current["text"])
                        analyze.assert_not_called()

                        # Qt repeats dataChanged for the same contents.  The
                        # pasted URL must not become a second grab.
                        source.qt_changed()
                        self.assertEqual(emitted, [])
                        analyze.assert_not_called()
                        self.assertEqual(grabber.link_count(), 0)

                        # A real change through the Qt fallback is still
                        # grabbed once.
                        newer = "https://example.com/after-qt-paste.zip"
                        current["text"] = newer
                        source.qt_changed()
                        self.assertEqual(emitted, [newer])
                        analyze.assert_called_once_with([newer], focus=False)
                finally:
                    source.stop()

    def test_manual_analyze_ignores_in_flight_background_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, _manager, _grabber):
                bridge = FakeBridge()
                source = ClipboardSource(
                    enabled=True, bridge_factory=lambda: bridge,
                    rediscover_ticks=1)
                source.textAvailable.connect(window._on_clipboard_text)
                emitted = []
                source.textAvailable.connect(emitted.append)
                window._clipboard_source = source
                window._clipboard_ready = True
                text = "https://example.com/manual-race.zip"
                try:
                    with mock.patch.object(window, "_analyze") as analyze:
                        # A background read is already in flight when the user
                        # clicks Analyze; a Klipper change force-emits that old
                        # read before the manual callback.
                        source.poll()
                        window._analyze_clipboard()
                        bridge.changed.emit()
                        bridge.finish(text)

                        # The background emission really happened, but the
                        # pending manual read kept it from analyzing.
                        self.assertEqual(emitted, [text])
                        analyze.assert_called_once_with([text])
                        self.assertFalse(window._manual_clipboard_pending)

                        # The same text from the next background poll is still
                        # not a second grab.
                        source.poll()
                        bridge.finish(text)
                        analyze.assert_called_once_with([text])

                        # A genuinely new copy after the manual read is still
                        # monitored; pending suppression does not lose it.
                        newer = "https://example.com/after-race.zip"
                        source.poll()
                        bridge.finish(newer)
                        self.assertIn(mock.call([newer], focus=False),
                                      analyze.call_args_list)
                        self.assertEqual(emitted, [text, newer])
                finally:
                    source.stop()

    def test_window_sets_folder_for_multi_selected_links_and_moves_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom"
            custom.mkdir()
            with self._window(tmp) as (window, manager, grabber):
                first = GrabLink(url="https://example.com/a.bin", name="a.bin")
                second = GrabLink(url="https://example.com/b.bin", name="b.bin")
                third = GrabLink(url="https://example.com/c.bin", name="c.bin")
                package = GrabPackage(key="pkg", name="Pkg", links=[first, second])
                other = GrabPackage(key="other", name="Other", links=[third])
                grabber.packages = [package, other]
                grabber._by_key = {"pkg": package, "other": other}
                panel = window.grabber_page
                panel.rebuild(grabber.packages)
                tree = panel.tree
                tree.clearSelection()
                tree._items[first.uid].setSelected(True)
                tree._items[third.uid].setSelected(True)
                triggered = []

                def choose(menu, *_args, **_kwargs):
                    for action in menu.actions():
                        submenu = action.menu()
                        if submenu is None:
                            continue
                        entry = next(entry for entry in submenu.actions()
                                     if entry.text() == "Set download folder…")
                        triggered.append(True)
                        entry.trigger()
                        return

                with mock.patch.object(QMenu, "exec", choose), \
                        mock.patch(
                            "jdlite.ui.mainwindow.QFileDialog.getExistingDirectory",
                            return_value=str(custom)) as picker:
                    tree._show_menu(
                        tree.visualItemRect(tree._items[first.uid]).center())
                    self.app.processEvents()
                self.assertEqual(triggered, [True])
                picker.assert_called_once()
                self.assertEqual(first.folder, str(custom))
                self.assertEqual(second.folder, "")
                self.assertEqual(third.folder, str(custom))
                pkg_item = tree._package_items["pkg"]
                folders = {pkg_item.child(index).text(0): pkg_item.child(index).text(6)
                           for index in range(pkg_item.childCount())}
                self.assertEqual(folders, {"a.bin": str(custom), "b.bin": ""})

                # The same package splits by link folder in one move.
                window._move_grabbed({first.uid, second.uid, third.uid})
                paths = {link.name: Path(link.path)
                         for _pkg, link in manager.iter_links()}
                self.assertEqual(paths["a.bin"], custom / "a.bin")
                self.assertEqual(paths["b.bin"], Path(tmp) / "Pkg" / "b.bin")
                self.assertEqual(paths["c.bin"], custom / "c.bin")
                self.assertEqual(grabber.packages, [])

    def test_clear_grabber_allows_same_clipboard_link_again(self):
        payload = b"reenter payload"
        with tempfile.TemporaryDirectory() as tmp, LocalServer(payload) as server:
            with self._window(tmp) as (window, _manager, grabber):
                bridge = FakeBridge()
                source = ClipboardSource(
                    enabled=True, bridge_factory=lambda: bridge,
                    rediscover_ticks=1)
                source.textAvailable.connect(window._on_clipboard_text)
                window._clipboard_source = source
                window._clipboard_ready = True
                url = server.url("/reenter.bin")
                try:
                    source.poll()
                    bridge.changed.emit()
                    bridge.finish(url)
                    self._wait_for_grabber_url(grabber, url)
                    self.assertEqual(grabber.link_count(), 1)

                    window._clear_grabber()
                    self.assertEqual(grabber.link_count(), 0)
                    self.assertEqual(window.tabs.tabText(1), "LinkGrabber")

                    # Polling the untouched clipboard must not re-add the links.
                    source.poll()
                    bridge.finish(url)
                    QTest.qWait(100)
                    self.app.processEvents()
                    self.assertEqual(grabber.link_count(), 0)
                    self.assertFalse(grabber.busy)

                    # Re-copying the same link after the clear enters again.
                    bridge.changed.emit()
                    source.poll()
                    bridge.finish(url)
                    self._wait_for_grabber_url(grabber, url)
                    self.assertEqual(grabber.link_count(), 1)
                    self.assertEqual(window.tabs.tabText(1), "LinkGrabber (1)")

                    # Manual row removal also allows a later same-link copy.
                    uid = next(link.uid for package in grabber.packages
                               for link in package.links)
                    window._remove_grabbed({uid})
                    self.assertEqual(grabber.link_count(), 0)
                    source.poll()
                    bridge.finish(url)
                    QTest.qWait(100)
                    self.app.processEvents()
                    self.assertEqual(grabber.link_count(), 0)
                    bridge.changed.emit()
                    source.poll()
                    bridge.finish(url)
                    self._wait_for_grabber_url(grabber, url)
                    self.assertEqual(grabber.link_count(), 1)
                finally:
                    source.stop()

    def test_folder_picker_starts_at_inherited_package_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, _manager, grabber):
                link = GrabLink(url="https://example.com/a.bin", name="a.bin")
                package = GrabPackage(
                    key="pkg", name="Pkg", folder="/inherited", links=[link])
                grabber.packages = [package]
                grabber._by_key = {"pkg": package}
                with mock.patch(
                        "jdlite.ui.mainwindow.QFileDialog.getExistingDirectory",
                        return_value="") as picker:
                    window._set_grab_folder([], [link.uid])
                self.assertEqual(picker.call_args.args[-1], "/inherited")

    def test_merge_default_folders_different_names_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, grabber):
                self.assertTrue(manager.settings.folder_per_package)
                first = GrabPackage(
                    key="alpha", name="Alpha", folder="",
                    links=[GrabLink(url="https://example.com/a.bin", name="a.bin")],
                )
                second = GrabPackage(
                    key="beta", name="Beta", folder="",
                    links=[GrabLink(url="https://example.com/b.bin", name="b.bin")],
                )
                grabber.packages = [first, second]
                grabber._by_key = {"alpha": first, "beta": second}
                window.grabber_page.rebuild([first, second])

                with mock.patch("jdlite.ui.mainwindow.QMessageBox.warning") as warning:
                    window._merge_grab_packages(["alpha", "beta"])
                warning.assert_called_once()
                self.assertIn("different download folders", warning.call_args.args[2])
                self.assertEqual(grabber.packages, [first, second])

                window._move_grabbed({first.links[0].uid})
                window._move_grabbed({second.links[0].uid})
                paths = {link.name: Path(link.path)
                         for _package, link in manager.iter_links()}
                self.assertEqual(paths["a.bin"], Path(tmp) / "Alpha" / "a.bin")
                self.assertEqual(paths["b.bin"], Path(tmp) / "Beta" / "b.bin")


if __name__ == "__main__":
    unittest.main()
