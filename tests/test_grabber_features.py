"""Tests for the LinkGrabber workflow additions.

Covers the pure Packagizer rule engine, grabbed-link rename/folder/merge
operations, and the hand-off into the download manager.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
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
from PyQt6.QtWidgets import QApplication, QDialog, QMenu, QPushButton  # noqa: E402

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

    @staticmethod
    def _fake_mount_stat(mount: Path, folder: dict):
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if isinstance(path, (str, bytes, os.PathLike)):
                try:
                    name = os.path.abspath(os.fsdecode(os.fspath(path)))
                except (TypeError, ValueError):
                    return result
                if name == str(mount):
                    info = list(result)
                    info[1] = folder["ino"]
                    info[2] = folder["dev"]
                    return os.stat_result(info[:10])
            return result

        return fake_stat

    def _wait_until(self, manager: DownloadManager, predicate,
                    timeout: float = 15.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            manager.tick()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("condition was not met in time")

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


    def test_removing_link_deletes_only_its_partial_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")
                    first = manager.add_link(package, url="https://example.com/a.bin",
                                             name="a.bin")
                    second = manager.add_link(package, url="https://example.com/b.bin",
                                              name="b.bin")
                    first_part = Path(first.path + ".part")
                    first_meta = Path(first.path + ".part.json")
                    first_part.parent.mkdir(parents=True, exist_ok=True)
                    first_part.write_bytes(b"half")
                    first_meta.write_text("{}", encoding="utf-8")
                    second_part = Path(second.path + ".part")
                    second_part.write_bytes(b"other")

                    manager.remove_links([first.uid])
                    self.assertFalse(first_part.exists())
                    self.assertFalse(first_meta.exists())
                    self.assertTrue(second_part.exists(),
                                    "another download's temp file must stay")
                    self.assertIsNotNone(manager.lookup(second.uid))
                    self.assertEqual(second.path, str(Path(tmp) / "Pkg" / "b.bin"))
                finally:
                    manager.shutdown()

    def test_remove_from_list_cleans_temp_and_ytdlp_state_not_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")
                    http_link = manager.add_link(
                        package, url="https://example.com/final.bin", name="final.bin")
                    final = Path(http_link.path)
                    final.parent.mkdir(parents=True, exist_ok=True)
                    final.write_bytes(b"finished payload")
                    http_link.state = State.FINISHED
                    stale_part = Path(http_link.path + ".part")
                    stale_part.write_bytes(b"stale")
                    manager.remove_links([http_link.uid])
                    self.assertTrue(final.exists(),
                                    "finished payload stays without delete_files")
                    self.assertFalse(stale_part.exists())

                    yt = manager.add_link(package, url="https://example.com/watch",
                                          name="movie.mp4", engine="ytdlp")
                    base = Path(yt.path)
                    yt_part = base.with_name(base.name + ".part")
                    yt_state = base.with_name(base.name + ".ytdl")
                    fragment = base.with_name(base.stem + ".f137.mp4.part")
                    temp_dir = base.with_name(base.name + ".temp")
                    completed = base.with_name(base.stem + ".f137.mp4")
                    for item in (yt_part, yt_state, fragment, completed):
                        item.write_bytes(b"partial")
                    temp_dir.mkdir()
                    yt.state = State.FAILED
                    manager.remove_links([yt.uid])
                    self.assertFalse(yt_part.exists())
                    self.assertFalse(yt_state.exists())
                    self.assertFalse(fragment.exists())
                    self.assertFalse(completed.exists(),
                                     "unmerged yt-dlp format streams are temp data")
                    self.assertFalse(temp_dir.exists())
                    self.assertFalse(base.exists())
                finally:
                    manager.shutdown()

    def test_clean_errors_removes_failed_links_and_all_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Errors")
                    failed = manager.add_link(
                        package, url="https://example.com/failed.bin",
                        name="failed.bin")
                    failed.state = State.FAILED
                    failed.error = "connection failed"
                    base = Path(failed.path)
                    base.parent.mkdir(parents=True, exist_ok=True)
                    temps = [Path(failed.path + suffix) for suffix in
                             (".part", ".part.json", ".part.json.tmp",
                              ".ytdl", ".temp")]
                    for temp in temps[:-1]:
                        temp.write_bytes(b"temp")
                    temps[-1].mkdir()

                    media_pkg = manager.add_package("Media")
                    media = manager.add_link(
                        media_pkg, url="https://example.com/watch",
                        name="movie.mp4", engine="ytdlp")
                    media.state = State.FAILED
                    media_base = Path(media.path)
                    media_base.parent.mkdir(parents=True, exist_ok=True)
                    stream = media_base.with_name(media_base.stem + ".f137.mp4")
                    stream.write_bytes(b"format stream")

                    paused_pkg = manager.add_package("Paused")
                    paused = manager.add_link(
                        paused_pkg, url="https://example.com/keep.bin",
                        name="keep.bin")
                    paused.state = State.PAUSED
                    keep_part = Path(paused.path + ".part")
                    keep_part.parent.mkdir(parents=True, exist_ok=True)
                    keep_part.write_bytes(b"keep me")

                    done_pkg = manager.add_package("Done")
                    done = manager.add_link(
                        done_pkg, url="https://example.com/done.bin",
                        name="done.bin")
                    done_file = Path(done.path)
                    done_file.parent.mkdir(parents=True, exist_ok=True)
                    done_file.write_bytes(b"finished payload")
                    done.state = State.FINISHED

                    self.assertEqual(manager.remove_failed(), 2)
                    self.assertIsNone(manager.lookup(failed.uid))
                    self.assertIsNone(manager.lookup(media.uid))
                    for temp in temps:
                        self.assertFalse(temp.exists(), temp)
                    self.assertFalse(stream.exists())
                    self.assertNotIn("Errors", [p.name for p in manager.packages])
                    self.assertNotIn("Media", [p.name for p in manager.packages])
                    self.assertIsNotNone(manager.lookup(paused.uid))
                    self.assertTrue(keep_part.exists())
                    self.assertIsNotNone(manager.lookup(done.uid))
                    self.assertTrue(done_file.exists())
                    self.assertEqual(manager.remove_failed(), 0)
                finally:
                    manager.shutdown()

    def test_clean_errors_removes_orphaned_temp_sidecars_in_download_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            outside = Path(tmp) / "outside"
            nested = root / "Pkg" / "nested"
            nested.mkdir(parents=True)
            custom_root = Path(tmp) / "custom_downloads"
            custom_root.mkdir()
            outside.mkdir()
            orphan_tmp = nested / "old.gguf.part.json.tmp"
            orphan_part = nested / "old.bin.part"
            orphan_frag = nested / "old.mp4.part-Frag3"
            orphan_ytdl = nested / "old.mp4.ytdl"
            orphan_temp_dir = nested / "old.mp4.temp"
            for path in (orphan_tmp, orphan_part, orphan_frag, orphan_ytdl):
                path.write_bytes(b"temp")
            orphan_temp_dir.mkdir()
            (orphan_temp_dir / "frag.part").write_bytes(b"temp")
            final_payload = nested / "movie.mp4"
            final_payload.write_bytes(b"final")
            unknown_suffix = nested / "notes.tmp"
            unknown_suffix.write_bytes(b"keep")
            outside_tmp = outside / "outside.bin.part.json.tmp"
            outside_tmp.write_bytes(b"")
            custom_orphan = custom_root / "old.bin.part.json.tmp"
            custom_orphan.write_bytes(b"")
            custom_final = custom_root / "keep.bin"
            custom_final.write_bytes(b"custom final")

            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(str(root))
                try:
                    package = manager.add_package("Live")
                    active = manager.add_link(
                        package, url="https://example.com/active.bin",
                        name="active.bin")
                    active.state = State.ACTIVE
                    active_temp = Path(active.path + ".part")
                    active_temp.parent.mkdir(parents=True, exist_ok=True)
                    active_temp.write_bytes(b"active partial")
                    done = manager.add_link(
                        package, url="https://example.com/done.bin",
                        name="done.bin")
                    done_file = Path(done.path)
                    done_file.write_bytes(b"finished payload")
                    done.state = State.FINISHED
                    done_stale = Path(done.path + ".part.json.tmp")
                    done_stale.write_bytes(b"owned but stale")
                    failed = manager.add_link(
                        package, url="https://example.com/failed.bin",
                        name="failed.bin")
                    failed.state = State.FAILED
                    failed_part = Path(failed.path + ".part")
                    failed_part.write_bytes(b"failed partial")
                    custom_pkg = manager.add_package("Custom")
                    custom_pkg.folder = str(custom_root)
                    custom_link = manager.add_link(
                        custom_pkg, url="https://example.com/custom.bin",
                        name="custom.bin")
                    custom_link.state = State.FAILED

                    report = manager.clean_errors()
                    self.assertEqual(report.failed_links, 2)
                    self.assertEqual(report.orphan_files, 6)
                    self.assertEqual(report.remaining, [])
                    for orphan in (orphan_tmp, orphan_part, orphan_frag,
                                   orphan_ytdl, orphan_temp_dir):
                        self.assertFalse(orphan.exists(), orphan)
                    self.assertFalse(failed_part.exists())
                    self.assertIsNone(manager.lookup(failed.uid))
                    self.assertFalse(custom_orphan.exists())
                    self.assertTrue(custom_final.exists())
                    self.assertTrue(final_payload.exists())
                    self.assertTrue(unknown_suffix.exists())
                    self.assertTrue(outside_tmp.exists(),
                                    "temp files outside the download roots must stay")
                    self.assertTrue(active_temp.exists(),
                                    "an active link's temp file must stay")
                    self.assertTrue(done_file.exists())
                    self.assertTrue(done_stale.exists(),
                                    "temp files owned by remaining links must stay")
                    self.assertIsNotNone(manager.lookup(active.uid))
                    self.assertIsNotNone(manager.lookup(done.uid))
                    self.assertEqual(manager.remove_failed(), 0)
                finally:
                    manager.shutdown()

    def test_clean_errors_sweeps_previous_download_root_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_root = Path(tmp) / "old_downloads"
            new_root = Path(tmp) / "new_downloads"
            outside = Path(tmp) / "outside"
            nested = old_root / "OldPkg" / "nested"
            nested.mkdir(parents=True)
            new_root.mkdir()
            outside.mkdir()
            store = Path(tmp) / "downloads.json"
            old_orphan = nested / "old.gguf.part.json.tmp"
            old_part = nested / "old.bin.part"
            old_final = nested / "movie.mp4"
            old_unknown = nested / "notes.tmp"
            outside_tmp = outside / "outside.bin.part.json.tmp"
            old_orphan.write_bytes(b"")
            old_part.write_bytes(b"temp")
            old_final.write_bytes(b"final payload")
            old_unknown.write_bytes(b"keep")
            outside_tmp.write_bytes(b"")

            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(old_root))
                try:
                    package = manager.add_package("OldPkg")
                    done = manager.add_link(
                        package, url="https://example.com/done.bin",
                        name="done.bin")
                    done_file = Path(done.path)
                    done_file.parent.mkdir(parents=True, exist_ok=True)
                    done_file.write_bytes(b"finished payload")
                    done.state = State.FINISHED
                    owned_tmp = Path(done.path + ".part.json.tmp")
                    owned_tmp.write_bytes(b"owned by a remaining link")
                    manager.settings.download_dir = str(new_root)
                    manager.sync_download_dir()
                finally:
                    manager.shutdown()

                saved = json.loads(store.read_text(encoding="utf-8"))
                self.assertIn(str(old_root.resolve()), saved["download_roots"])
                self.assertIn(str(new_root.resolve()), saved["download_roots"])

                restarted = self._manager(str(new_root))
                try:
                    late_orphan = nested / "late.mp4.part-Frag2"
                    late_orphan.write_bytes(b"temp")
                    report = restarted.clean_errors()
                    self.assertEqual(report.failed_links, 0)
                    self.assertEqual(report.orphan_files, 3)
                    self.assertEqual(report.remaining, [])
                    for orphan in (old_orphan, old_part, late_orphan):
                        self.assertFalse(orphan.exists(), orphan)
                    self.assertTrue(old_final.exists())
                    self.assertTrue(old_unknown.exists())
                    self.assertTrue(outside_tmp.exists(),
                                    "files outside remembered roots must stay")
                    self.assertTrue(owned_tmp.exists(),
                                    "temp files owned by remaining links must stay")
                    self.assertIsNotNone(restarted.lookup(done.uid))
                finally:
                    restarted.shutdown()

    def test_clean_errors_does_not_follow_symlinked_previous_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_root = Path(tmp) / "old_downloads"
            new_root = Path(tmp) / "new_downloads"
            outside = Path(tmp) / "outside"
            old_root.mkdir()
            new_root.mkdir()
            outside.mkdir()
            store = Path(tmp) / "downloads.json"
            outside_part = outside / "unrelated.bin.part"
            outside_meta = outside / "unrelated.gguf.part.json.tmp"
            outside_part.write_bytes(b"unrelated temp")
            outside_meta.write_bytes(b"")

            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(old_root))
                try:
                    manager.settings.download_dir = str(new_root)
                    manager.sync_download_dir()
                    old_root.rmdir()
                    old_root.symlink_to(outside, target_is_directory=True)
                    report = manager.clean_errors()
                    self.assertEqual(report.failed_links, 0)
                    self.assertEqual(report.orphan_files, 0)
                    self.assertFalse(report.remaining)
                finally:
                    manager.shutdown()
                self.assertTrue(outside_part.exists(),
                                "a replaced saved root must not follow its symlink")
                self.assertTrue(outside_meta.exists())

                restarted = self._manager(str(new_root))
                try:
                    report = restarted.clean_errors()
                    self.assertEqual(report.orphan_files, 0)
                    self.assertEqual(report.remaining, [])
                    self.assertTrue(outside_part.exists())
                    self.assertTrue(outside_meta.exists())
                finally:
                    restarted.shutdown()

    def test_clean_errors_remembers_saved_scope_after_closed_folder_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_root = Path(tmp) / "old_downloads"
            new_root = Path(tmp) / "new_downloads"
            outside = Path(tmp) / "outside"
            nested = old_root / "Pkg"
            nested.mkdir(parents=True)
            new_root.mkdir()
            outside.mkdir()
            store = Path(tmp) / "downloads.json"
            orphan = nested / "old.bin.part"
            orphan.write_bytes(b"temp")
            outside_temp = outside / "bad.bin.part"
            outside_temp.write_bytes(b"temp")
            relative = os.path.relpath(outside, Path.cwd())
            store.write_text(json.dumps({
                "version": 1,
                "download_dir": str(old_root),
                "folder_per_package": True,
                "download_roots": [relative, 5, None, ""],
                "packages": [],
            }), encoding="utf-8")

            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(new_root))
                try:
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertIn(str(old_root.resolve()), saved["download_roots"])
                    self.assertIn(str(new_root.resolve()), saved["download_roots"])
                    self.assertNotIn(relative, saved["download_roots"])
                    report = manager.clean_errors()
                    self.assertEqual(report.orphan_files, 1)
                    self.assertEqual(report.remaining, [])
                    self.assertFalse(orphan.exists())
                    self.assertTrue(outside_temp.exists(),
                                    "malformed or relative history entries must not sweep")
                finally:
                    manager.shutdown()

    def test_clean_errors_remembers_removed_custom_package_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            custom = Path(tmp) / "custom"
            nested = custom / "deep"
            root.mkdir()
            nested.mkdir(parents=True)
            store = Path(tmp) / "downloads.json"
            orphan = nested / "gone.bin.part"
            final = nested / "keep.bin"
            orphan.write_bytes(b"temp")
            final.write_bytes(b"final payload")

            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(root))
                try:
                    package = manager.add_package("Custom", folder=str(custom))
                    link = manager.add_link(
                        package, url="https://example.com/custom.bin",
                        name="custom.bin")
                    self.assertIsNotNone(link)
                    manager.remove_links([link.uid])
                    self.assertEqual(manager.packages, [])
                finally:
                    manager.shutdown()

                restarted = self._manager(str(root))
                try:
                    report = restarted.clean_errors()
                    self.assertEqual(report.failed_links, 0)
                    self.assertEqual(report.orphan_files, 1)
                    self.assertEqual(report.remaining, [])
                    self.assertFalse(orphan.exists())
                    self.assertTrue(final.exists())
                finally:
                    restarted.shutdown()

    def test_clean_errors_preserves_finished_payload_named_like_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            root.mkdir()
            store = Path(tmp) / "downloads.json"
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(root))
                package = manager.add_package("Archive")
                link = manager.add_link(
                    package, url="https://example.com/archive.part",
                    name="archive.part")
                payload = Path(link.path)
                payload.parent.mkdir(parents=True, exist_ok=True)
                payload.write_bytes(b"final archive payload")
                manager._on_done(package, link, str(payload),
                                 len(b"final archive payload"), {})
                self.assertEqual(manager.remove_finished(), 1)
                self.assertIsNone(manager.lookup(link.uid))
                self.assertTrue(payload.exists())
                manager.shutdown()

                restarted = self._manager(str(root))
                try:
                    report = restarted.clean_errors()
                    self.assertEqual(report.failed_links, 0)
                    self.assertEqual(report.orphan_files, 0)
                    self.assertTrue(payload.exists(),
                                    "a finished payload named .part must survive")
                    orphan = root / "old.part.json.tmp"
                    orphan.write_bytes(b"")
                    report = restarted.clean_errors()
                    self.assertEqual(report.orphan_files, 1)
                    self.assertFalse(orphan.exists())
                    self.assertTrue(payload.exists())
                finally:
                    restarted.shutdown()

    def test_delete_files_for_local_link_keeps_unrelated_sidecars(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    local = Path(tmp) / "movie.mp4"
                    local.write_bytes(b"local movie")
                    sibling_part = Path(str(local) + ".part")
                    sibling_meta = Path(str(local) + ".part.json.tmp")
                    sibling_part.write_bytes(b"unrelated partial")
                    sibling_meta.write_bytes(b"")
                    package = manager.add_package("Local")
                    link = manager.add_link(package, url=str(local), engine="file")
                    self.assertEqual(link.engine, "file")
                    manager.remove_links([link.uid], delete_files=True)
                    self.assertFalse(local.exists())
                    self.assertTrue(sibling_part.exists(),
                                    "a local-file link must not claim sibling temp names")
                    self.assertTrue(sibling_meta.exists())
                finally:
                    manager.shutdown()

    def test_remove_finished_scans_each_folder_once_per_batch(self):
        from jdlite import ytdlp_artifacts
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Done")
                    folder = Path(tmp) / "Done"
                    folder.mkdir()
                    uids = []
                    for index in range(20):
                        link = manager.add_link(
                            package, url=f"https://example.com/watch/{index}",
                            name=f"movie{index}.mp4", engine="ytdlp")
                        Path(link.path).write_bytes(b"payload")
                        link.state = State.FINISHED
                        uids.append(link.uid)
                    manager._settled.add(uids[0])
                    with mock.patch.object(
                            ytdlp_artifacts, "_read_directory",
                            wraps=ytdlp_artifacts._read_directory) as read:
                        self.assertEqual(manager.remove_finished(), 20)
                    # One shared snapshot for protection, plus one folder list
                    # for each removed link's own cleanup. The old loop listed
                    # every remaining link's folder on every removal (O(N^2)).
                    self.assertLessEqual(read.call_count, 22)
                    self.assertEqual(manager._settled, set())
                finally:
                    manager.shutdown()

    def test_clean_errors_prunes_missing_finished_paths_but_keeps_missing_drive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            root.mkdir()
            store = Path(tmp) / "downloads.json"
            gone = root / "deleted.bin"
            gone.write_bytes(b"finished payload")
            unmounted = Path(tmp) / "unplugged-drive" / "archive.part"
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(root))
                try:
                    package = manager.add_package("Archive")
                    manager.add_link(package, url=str(gone), engine="file")
                    manager.remove_finished()
                    gone.unlink()
                    manager._final_payloads.add(str(unmounted))
                    manager.prepare_clean_errors()
                    self.assertNotIn(str(gone), manager._final_payloads)
                    self.assertIn(str(unmounted), manager._final_payloads,
                                  "a missing folder may be an unmounted drive")
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertNotIn(str(gone), saved["finished_paths"])
                    self.assertIn(str(unmounted), saved["finished_paths"])
                finally:
                    manager.shutdown()

    def test_clean_errors_keeps_temp_named_payload_when_mountpoint_remains(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount = Path(tmp) / "drive"
            mount.mkdir()
            store = Path(tmp) / "downloads.json"
            payload = mount / "archive.part"
            folder = {"dev": 11, "ino": 101}
            settings = Settings(download_dir=str(mount))
            settings.folder_per_package = False
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store), \
                    mock.patch("os.stat",
                               side_effect=self._fake_mount_stat(mount, folder)):
                manager = self._manager(str(mount), settings)
                try:
                    package = manager.add_package("Archive")
                    link = manager.add_link(
                        package, url="https://example.com/archive.part",
                        name="archive.part")
                    self.assertEqual(Path(link.path), payload)
                    payload.write_bytes(b"finished archive")
                    manager._on_done(package, link, str(payload),
                                     payload.stat().st_size, {})
                    self.assertEqual(manager.remove_finished(), 1)
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertEqual(
                        saved["finished_folders"][str(payload)], [11, 101])

                    # The drive is unmounted: the file is gone, but the
                    # mount-point folder still exists on another filesystem.
                    payload.unlink()
                    folder.update(dev=22, ino=202)
                    report = manager.clean_errors()
                    self.assertEqual(report.orphan_files, 0)
                    self.assertIn(str(payload), manager._final_payloads)
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertIn(str(payload), saved["finished_paths"])
                    self.assertEqual(
                        saved["finished_folders"][str(payload)], [11, 101])
                finally:
                    manager.shutdown()

                # A restart while the drive is still away keeps the path.
                restarted = self._manager(str(mount), settings)
                try:
                    report = restarted.clean_errors()
                    self.assertEqual(report.orphan_files, 0)
                    self.assertIn(str(payload), restarted._final_payloads)
                finally:
                    restarted.shutdown()

                # The drive returns with the payload and an orphan temp file.
                folder.update(dev=11, ino=101)
                payload.write_bytes(b"finished archive")
                orphan = mount / "stale.part"
                orphan.write_bytes(b"temporary")
                restarted = self._manager(str(mount), settings)
                try:
                    report = restarted.clean_errors()
                    self.assertEqual(report.orphan_files, 1)
                    self.assertFalse(orphan.exists())
                    self.assertTrue(payload.exists(),
                                    "a finished .part payload must stay protected")
                    self.assertIn(str(payload), restarted._final_payloads)
                finally:
                    restarted.shutdown()

    def test_remove_delete_files_while_unmounted_deletes_when_drive_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount = Path(tmp) / "drive"
            mount.mkdir()
            store = Path(tmp) / "downloads.json"
            payload = mount / "clip.part"
            folder = {"dev": 11, "ino": 101}
            settings = Settings(download_dir=str(mount))
            settings.folder_per_package = False
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store), \
                    mock.patch("os.stat",
                               side_effect=self._fake_mount_stat(mount, folder)):
                manager = self._manager(str(mount), settings)
                try:
                    package = manager.add_package("Archive")
                    link = manager.add_link(
                        package, url="https://example.com/clip.part",
                        name="clip.part")
                    self.assertEqual(Path(link.path), payload)
                    payload.write_bytes(b"finished clip")
                    manager._on_done(package, link, str(payload),
                                     payload.stat().st_size, {})
                    guard = manager.add_link(
                        package, url="https://example.com/guard.part",
                        name="guard.part")
                    guard_payload = Path(guard.path)
                    guard_payload.write_bytes(b"finished guard")
                    manager._on_done(package, guard, str(guard_payload),
                                     guard_payload.stat().st_size, {})

                    # Remove and delete while the drive is unmounted. The file
                    # cannot be deleted now, so the delete stays pending.
                    payload.unlink()
                    guard_payload.unlink()
                    folder.update(dev=22, ino=202)
                    # A same-name file on the mount-point filesystem is not
                    # the payload: it must stay while the drive is away.
                    guard_payload.write_bytes(b"not the payload")
                    manager.remove_links([link.uid, guard.uid],
                                         delete_files=True)
                    self.assertIsNone(manager.lookup(link.uid))
                    self.assertIsNone(manager.lookup(guard.uid))
                    self.assertTrue(guard_payload.exists(),
                                    "the mount-point file must stay")
                    self.assertIn(str(payload), manager._final_payloads)
                    self.assertIn(str(guard_payload), manager._final_payloads)
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertIn(str(payload), saved["finished_paths"])
                    self.assertIn(str(payload), saved["pending_deletions"])
                    self.assertIn(str(guard_payload),
                                  saved["pending_deletions"])
                    self.assertEqual(
                        saved["finished_folders"][str(payload)], [11, 101])
                    self.assertEqual(
                        saved["finished_folders"][str(guard_payload)],
                        [11, 101])

                    manager.tick()
                    self.assertTrue(guard_payload.exists())
                    self.assertIn(str(payload), manager._pending_deletions)
                    self.assertIn(str(guard_payload),
                                  manager._pending_deletions)
                    guard_payload.unlink()
                finally:
                    manager.shutdown()

                # The pending delete survives a restart while the drive is away.
                restarted = self._manager(str(mount), settings)
                try:
                    restarted.tick()
                    self.assertIn(str(payload), restarted._pending_deletions)
                    self.assertIn(str(guard_payload),
                                  restarted._pending_deletions)

                    # The drive returns while the app is running, with the
                    # payloads and an orphan temp file.
                    folder.update(dev=11, ino=101)
                    payload.write_bytes(b"finished clip")
                    guard_payload.write_bytes(b"finished guard")
                    orphan = mount / "orphan.part"
                    orphan.write_bytes(b"temporary")
                    restarted.tick()
                    self.assertFalse(payload.exists(),
                                     "the pending delete must run on return")
                    self.assertFalse(guard_payload.exists())
                    self.assertNotIn(str(payload),
                                     restarted._pending_deletions)
                    self.assertNotIn(str(guard_payload),
                                     restarted._pending_deletions)
                    self.assertNotIn(str(payload), restarted._final_payloads)
                    restarted.save()
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertNotIn(str(payload), saved["pending_deletions"])
                    self.assertNotIn(str(payload), saved["finished_paths"])
                    report = restarted.clean_errors()
                    self.assertEqual(report.orphan_files, 1)
                    self.assertFalse(orphan.exists())
                finally:
                    restarted.shutdown()

    def test_remove_delete_files_retries_when_unlink_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Archive")
                    link = manager.add_link(
                        package, url="https://example.com/film.bin",
                        name="film.bin")
                    payload = Path(link.path)
                    payload.parent.mkdir(parents=True, exist_ok=True)
                    payload.write_bytes(b"finished film")
                    manager._on_done(package, link, str(payload),
                                     payload.stat().st_size, {})
                    real_unlink = Path.unlink

                    def deny(path, *args, **kwargs):
                        if path == payload:
                            raise PermissionError("read-only")
                        return real_unlink(path, *args, **kwargs)

                    with mock.patch.object(Path, "unlink", autospec=True,
                                           side_effect=deny):
                        manager.remove_links([link.uid], delete_files=True)
                    self.assertTrue(payload.exists())
                    self.assertIn(str(payload), manager._pending_deletions)
                    self.assertIn(str(payload), manager._final_payloads)

                    manager.tick()
                    self.assertFalse(payload.exists())
                    self.assertNotIn(str(payload), manager._pending_deletions)
                    self.assertNotIn(str(payload), manager._final_payloads)
                finally:
                    manager.shutdown()

    def test_saved_payload_folder_id_survives_mountpoint_same_name_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount = Path(tmp) / "drive"
            mount.mkdir()
            store = Path(tmp) / "downloads.json"
            payload = mount / "clip.bin"
            folder = {"dev": 11, "ino": 101}
            settings = Settings(download_dir=str(mount))
            settings.folder_per_package = False
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store), \
                    mock.patch("os.stat",
                               side_effect=self._fake_mount_stat(mount, folder)):
                manager = self._manager(str(mount), settings)
                try:
                    package = manager.add_package("Archive")
                    link = manager.add_link(
                        package, url="https://example.com/clip.bin",
                        name="clip.bin")
                    self.assertEqual(Path(link.path), payload)
                    payload.write_bytes(b"finished clip")
                    manager._on_done(package, link, str(payload),
                                     payload.stat().st_size, {})
                    manager.save()
                finally:
                    manager.shutdown()

                # The drive is away and a same-name file sits on the mount
                # point. Loading and pruning must keep the saved folder id.
                payload.unlink()
                folder.update(dev=22, ino=202)
                payload.write_bytes(b"mount-point file")
                restarted = self._manager(str(mount), settings)
                try:
                    restarted.prepare_clean_errors()
                    self.assertEqual(
                        restarted._final_payload_folders[str(payload)],
                        (11, 101))
                    _package, saved_link = next(restarted.iter_links())
                    restarted.remove_links([saved_link.uid],
                                           delete_files=True)
                    self.assertTrue(payload.exists(),
                                    "the mount-point file must stay")
                    self.assertIn(str(payload),
                                  restarted._pending_deletions)
                    restarted.tick()
                    self.assertTrue(payload.exists(),
                                    "the mount-point file must stay")
                    self.assertIn(str(payload),
                                  restarted._pending_deletions)
                finally:
                    restarted.shutdown()

    def test_saved_pending_delete_without_folder_id_never_unlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            root.mkdir()
            payload = root / "clip.bin"
            payload.write_bytes(b"same-name mount-point file")
            store = Path(tmp) / "downloads.json"
            store.write_text(json.dumps({
                "version": 1,
                "saved": 0.0,
                "download_dir": str(root),
                "folder_per_package": False,
                "finished_paths": [str(payload)],
                "finished_folders": {},
                "pending_deletions": [str(payload)],
                "download_roots": [str(root)],
                "packages": [],
            }), encoding="utf-8")
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(root))
                try:
                    self.assertNotIn(str(payload), manager._pending_deletions)
                    self.assertIn(str(payload), manager._final_payloads)
                    manager.tick()
                    manager.save()
                    self.assertTrue(payload.exists())
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertEqual(saved["pending_deletions"], [])
                    self.assertIn(str(payload), saved["finished_paths"])
                finally:
                    manager.shutdown()

    def test_cancelled_no_folder_id_pending_delete_keeps_payload_protected(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount = Path(tmp) / "drive"
            mount.mkdir()
            store = Path(tmp) / "downloads.json"
            payload = mount / "clip.part"
            folder = {"dev": 11, "ino": 101}
            settings = Settings(download_dir=str(mount))
            settings.folder_per_package = False
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store), \
                    mock.patch("os.stat",
                               side_effect=self._fake_mount_stat(mount, folder)):
                manager = self._manager(str(mount), settings)
                try:
                    package = manager.add_package("Archive")
                    link = manager.add_link(
                        package, url="https://example.com/clip.part",
                        name="clip.part")
                    self.assertEqual(Path(link.path), payload)
                    payload.write_bytes(b"finished clip")
                    manager._on_done(package, link, str(payload),
                                     payload.stat().st_size, {})
                    manager.save()
                finally:
                    manager.shutdown()
                saved = json.loads(store.read_text(encoding="utf-8"))
                # Simulate an old save: pending delete without a folder id.
                saved["finished_folders"].pop(str(payload), None)
                saved["pending_deletions"] = [str(payload)]
                store.write_text(json.dumps(saved), encoding="utf-8")

                # The drive is away and the finished link is still listed.
                payload.unlink()
                folder.update(dev=22, ino=202)
                manager = self._manager(str(mount), settings)
                try:
                    self.assertEqual(manager._pending_deletions, set())
                    self.assertIn(str(payload), manager._final_payloads)
                    # Removing the finished row without deleting files must
                    # keep the missing payload protected.
                    manager.remove_finished()
                    self.assertIn(str(payload), manager._final_payloads)
                finally:
                    manager.shutdown()

                # The drive returns. Clean errors must not sweep the .part
                # payload, and no pending delete can run.
                folder.update(dev=11, ino=101)
                payload.write_bytes(b"returned payload")
                manager = self._manager(str(mount), settings)
                try:
                    report = manager.clean_errors()
                    self.assertEqual(report.orphan_files, 0)
                    self.assertTrue(payload.exists())
                    self.assertEqual(manager._pending_deletions, set())
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertEqual(saved["pending_deletions"], [])
                    self.assertIn(str(payload), saved["finished_paths"])
                finally:
                    manager.shutdown()

    def test_interim_dict_pending_deletions_are_protected_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            root.mkdir()
            dated = root / "dated.part"
            legacy = root / "legacy.part"
            dated.write_bytes(b"dated payload")
            legacy.write_bytes(b"legacy payload")
            store = Path(tmp) / "downloads.json"
            store.write_text(json.dumps({
                "version": 1,
                "saved": 0.0,
                "download_dir": str(root),
                "folder_per_package": False,
                "finished_paths": [],
                "finished_folders": {},
                "pending_deletions": {
                    str(dated): [11, 101],
                    str(legacy): None,
                },
                "download_roots": [str(root)],
                "packages": [],
            }), encoding="utf-8")
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(root))
                try:
                    self.assertEqual(manager._pending_deletions, set())
                    self.assertIn(str(dated), manager._final_payloads)
                    self.assertIn(str(legacy), manager._final_payloads)
                    manager.tick()
                    report = manager.clean_errors()
                    self.assertEqual(report.orphan_files, 0)
                    self.assertTrue(dated.exists())
                    self.assertTrue(legacy.exists())
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertEqual(saved["pending_deletions"], [])
                    self.assertIn(str(dated), saved["finished_paths"])
                    self.assertIn(str(legacy), saved["finished_paths"])
                finally:
                    manager.shutdown()

    def test_remove_delete_files_leaves_directory_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Archive")
                    link = manager.add_link(
                        package, url="https://example.com/folder.bin",
                        name="folder.bin")
                    payload = Path(link.path)
                    payload.mkdir(parents=True)
                    link.state = State.FINISHED
                    manager._remember_final_payload(link.path)
                    manager.remove_links([link.uid], delete_files=True)
                    self.assertTrue(payload.is_dir())
                    self.assertNotIn(str(payload), manager._pending_deletions)
                    self.assertIn(str(payload), manager._final_payloads)
                finally:
                    manager.shutdown()

    def test_remove_finished_batch_keeps_local_files_named_like_sidecars(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    folder = Path(tmp) / "Mixed"
                    folder.mkdir()
                    package = manager.add_package("Mixed")
                    media = manager.add_link(
                        package, url="https://example.com/watch",
                        name="movie.mp4", engine="ytdlp")
                    media_path = Path(media.path)
                    media_path.write_bytes(b"media payload")
                    media.state = State.FINISHED
                    stream_named_local = folder / "movie.f137.mp4"
                    stream_named_local.write_bytes(b"user local stream file")
                    manager.add_link(package, url=str(stream_named_local),
                                     engine="file")
                    report = manager.add_link(
                        package, url="https://example.com/report.bin",
                        name="report.bin")
                    report_path = Path(report.path)
                    report_path.write_bytes(b"report payload")
                    report.state = State.FINISHED
                    part_named_local = folder / "report.bin.part"
                    part_named_local.write_bytes(b"user local part file")
                    manager.add_link(package, url=str(part_named_local),
                                     engine="file")

                    self.assertEqual(manager.remove_finished(), 4)
                    self.assertTrue(media_path.exists())
                    self.assertTrue(report_path.exists())
                    self.assertTrue(stream_named_local.exists(),
                                    "a batch removal must not delete a co-removed local file")
                    self.assertTrue(part_named_local.exists(),
                                    "a batch removal must not delete a co-removed .part file")
                finally:
                    manager.shutdown()

    def test_remove_links_batch_protects_pending_result_of_removed_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pending")
                    media = manager.add_link(
                        package, url="https://example.com/watch",
                        name="movie.mp4", engine="ytdlp")
                    clip = manager.add_link(
                        package, url="https://example.com/watch/clip",
                        name="clip.mp4", engine="ytdlp")
                    folder = Path(media.path).parent
                    folder.mkdir(parents=True, exist_ok=True)
                    stream = folder / "movie.f137.mp4"
                    stream.write_bytes(b"pending merge stream")
                    manager._results[clip.uid] = (
                        str(stream), stream.stat().st_size, {})
                    manager.remove_links([media.uid, clip.uid])
                    self.assertTrue(stream.exists(),
                                    "a pending result of a co-removed link must stay")
                finally:
                    manager.shutdown()

    def test_finishing_ytdlp_keeps_other_links_payload_and_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Clash")
                    media = manager.add_link(
                        package, url="https://example.com/watch",
                        name="movie.mp4", engine="ytdlp")
                    other = manager.add_link(
                        package, url="https://example.com/stream",
                        name="movie.f137.mp4")
                    media_path = Path(media.path)
                    other_path = Path(other.path)
                    other_temp = Path(other.path + ".part")
                    media_path.parent.mkdir(parents=True, exist_ok=True)
                    self.assertEqual(other_path, media_path.with_name("movie.f137.mp4"))
                    other_path.write_bytes(b"other payload")
                    other_temp.write_bytes(b"other partial")
                    stale = Path(media.path + ".part.json.tmp")
                    stale.write_bytes(b"")

                    manager._on_done(package, media, str(media_path),
                                     len(b"merged movie"), {})

                    self.assertEqual(media.state, State.FINISHED)
                    self.assertTrue(other_path.exists(),
                                    "another link's payload must survive cleanup")
                    self.assertEqual(other_path.read_bytes(), b"other payload")
                    self.assertTrue(other_temp.exists(),
                                    "another link's temp file must survive cleanup")
                    self.assertFalse(stale.exists())
                    self.assertIsNotNone(manager.lookup(other.uid))

                    self.assertEqual(manager.remove_finished(), 1)
                    self.assertIsNone(manager.lookup(media.uid))
                    self.assertTrue(other_path.exists())
                    self.assertTrue(other_temp.exists())
                    self.assertIsNotNone(manager.lookup(other.uid))
                finally:
                    manager.shutdown()

    def test_failed_resumable_download_keeps_temp_and_resumes(self):
        payload = bytes(range(256)) * 4096 + b"resume-after-failure"
        with tempfile.TemporaryDirectory() as tmp, LocalServer(payload) as server:
            root = Path(tmp)
            abort = {"on": True}
            original_write = server.handler._write

            def aborting_write(handler_self, data, slow):
                if abort["on"] and len(data) > 1:
                    sent = max(1, len(data) // 3)
                    handler_self.wfile.write(data[:sent])
                    handler_self.wfile.flush()
                    type(handler_self).bytes_served += sent
                    handler_self.close_connection = True
                    return
                original_write(handler_self, data, slow)

            server.handler._write = aborting_write
            settings = Settings(download_dir=str(root))
            settings.chunks_per_file = 1
            settings.retries = 0
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"), \
                    mock.patch("jdlite.manager.FILE_RETRIES", 0):
                manager = self._manager(str(root), settings)
                try:
                    package = manager.add_package("Fail")
                    link = manager.add_link(
                        package, url=server.url("/file.bin"),
                        name="file.bin", size=len(payload))
                    done_path = root / "done.bin"
                    done_path.parent.mkdir(parents=True, exist_ok=True)
                    done_path.write_bytes(b"done")
                    done = manager.add_link(
                        package, url="https://example.com/done.bin",
                        name="done.bin", size=4)
                    done.path = str(done_path)
                    done.state = State.FINISHED

                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FAILED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    part = Path(link.path + ".part")
                    meta = Path(link.path + ".part.json")
                    self.assertTrue(part.exists(),
                                    "a failed resumable job must keep its .part file")
                    self.assertTrue(meta.exists(),
                                    "a failed resumable job must keep its resume map")
                    meta_tmp = Path(str(meta) + ".tmp")
                    meta_tmp.write_bytes(b"stale meta temp")
                    saved = json.loads(meta.read_text(encoding="utf-8"))
                    self.assertGreater(sum(int(row.get("done") or 0)
                                           for row in saved.get("segments", [])), 0)
                    self.assertIsNotNone(manager.lookup(link.uid),
                                         "the failed download must stay in the list")
                    self.assertIn(link, package.links)

                    # Clean finished removes completed rows only; the failed
                    # download and its temp data stay until manual removal.
                    self.assertEqual(manager.remove_finished(), 1)
                    self.assertIsNone(manager.lookup(done.uid))
                    self.assertIsNotNone(manager.lookup(link.uid))
                    self.assertIn(link, package.links)
                    self.assertTrue(part.exists())
                    self.assertTrue(meta.exists())

                    # A manual Start resumes from the kept partial data.
                    abort["on"] = False
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(Path(link.path).read_bytes(), payload)
                    self.assertFalse(part.exists())
                    self.assertFalse(meta.exists())
                    self.assertFalse(meta_tmp.exists(),
                                     "a finished download must remove .part.json.tmp")
                finally:
                    manager.shutdown()

    def test_auto_retry_requeues_provider_error_and_resumes_failed_download(self):
        payload = bytes(range(256)) * 2048 + b"auto-retry-resume"
        with tempfile.TemporaryDirectory() as tmp, LocalServer(payload) as server:
            root = Path(tmp)
            abort = {"on": True}
            original_write = server.handler._write

            def aborting_write(handler_self, data, slow):
                if abort["on"] and len(data) > 1:
                    sent = max(1, len(data) // 3)
                    handler_self.wfile.write(data[:sent])
                    handler_self.wfile.flush()
                    type(handler_self).bytes_served += sent
                    handler_self.close_connection = True
                    return
                original_write(handler_self, data, slow)

            server.handler._write = aborting_write
            settings = Settings(download_dir=str(root))
            settings.chunks_per_file = 1
            settings.retries = 0
            settings.max_concurrent = 1
            settings.auto_retry_failed = True
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"), \
                    mock.patch("jdlite.manager.FILE_RETRIES", 0):
                manager = self._manager(str(root), settings)
                try:
                    package = manager.add_package("Retry")
                    link = manager.add_link(
                        package, url=server.url("/retry.bin"),
                        name="retry.bin", size=len(payload))
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.QUEUED
                                 and "next_try" in link.meta
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    part = Path(link.path + ".part")
                    meta = Path(link.path + ".part.json")
                    self.assertTrue(part.exists())
                    self.assertTrue(meta.exists())
                    self.assertTrue(link.error)
                    self.assertGreater(link.meta["next_try"], time.time())

                    # The provider recovers; the delayed retry resumes the
                    # kept partial data without a manual Start.
                    abort["on"] = False
                    link.meta["next_try"] = 0
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(Path(link.path).read_bytes(), payload)
                    self.assertFalse(part.exists())
                    self.assertFalse(meta.exists())
                finally:
                    manager.shutdown()

    def test_auto_retry_retries_provider_limits_and_apply_queues_failed_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(download_dir=str(root))
            settings.auto_retry_failed = True
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(root), settings)
                try:
                    package = manager.add_package("Limits")
                    link = manager.add_link(
                        package, url="https://example.test/problem.bin",
                        name="problem.bin", skip_duplicates=False)
                    link.state = State.ACTIVE
                    link.meta["attempts"] = 100
                    before = time.time()
                    manager._on_failed(
                        package, link,
                        "Ex-Load: You have to wait 23 hours")
                    self.assertEqual(link.state, State.QUEUED,
                                     "auto-retry must retry provider wait limits")
                    self.assertGreaterEqual(link.meta["next_try"], before + 299)
                    self.assertLessEqual(link.meta["next_try"], before + 302)

                    link.state = State.FAILED
                    link.error = "HTTP 403"
                    link.meta["attempts"] = 9
                    link.meta["next_try"] = time.time() + 999
                    manager.settings.auto_retry_failed = False
                    self.assertEqual(manager.apply_auto_retry(), 0)
                    self.assertEqual(link.state, State.FAILED)
                    manager.settings.auto_retry_failed = True
                    self.assertEqual(manager.apply_auto_retry(), 1)
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertEqual(link.error, "")
                    self.assertNotIn("attempts", link.meta)
                    self.assertNotIn("next_try", link.meta)

                    # With auto-retry off, a permanent error stays failed.
                    manager.settings.auto_retry_failed = False
                    link.state = State.ACTIVE
                    link.meta.pop("attempts", None)
                    manager._on_failed(package, link, "HTTP 403")
                    self.assertEqual(link.state, State.FAILED)
                    # A missing tool or unsupported URL cannot succeed on retry.
                    manager.settings.auto_retry_failed = True
                    link.state = State.ACTIVE
                    link.meta.pop("attempts", None)
                    manager._on_failed(
                        package, link, "yt-dlp: ERROR: Unsupported URL")
                    self.assertEqual(link.state, State.FAILED)

                    # Turning auto-retry off cancels a link waiting to retry.
                    manager.settings.auto_retry_failed = True
                    link.state = State.ACTIVE
                    link.meta.pop("attempts", None)
                    manager._on_failed(package, link, "HTTP 503")
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertTrue(link.meta.get("auto_retry"))
                    self.assertEqual(manager.set_auto_retry_enabled(False), 1)
                    self.assertEqual(link.state, State.FAILED)
                    self.assertNotIn("next_try", link.meta)
                    self.assertNotIn("auto_retry", link.meta)
                    self.assertEqual(manager.set_auto_retry_enabled(True), 1)
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertNotIn("attempts", link.meta)
                finally:
                    manager.shutdown()

    def test_change_link_location_moves_partial_and_temp_files_and_resumes(self):
        payload = bytes(range(256)) * 2048 + b"new-location"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            first_dir = root / "first"
            new_dir = root / "chosen"
            new_dir.mkdir()
            settings = Settings(download_dir=str(first_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("Change")
                    link = manager.add_link(
                        package, url=server.url("/move.bin"), name="move.bin",
                        size=len(payload))
                    old_path = Path(link.path)
                    old_part = Path(link.path + ".part")
                    old_meta = Path(link.path + ".part.json")
                    old_meta_tmp = Path(link.path + ".part.json.tmp")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: old_part.exists() and old_part.stat().st_size > 0,
                    )
                    manager.pause_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.PAUSED
                                 and link.uid not in manager._threads),
                    )
                    old_meta_tmp.write_bytes(b"stale meta temp")
                    self.assertTrue(manager.can_change_location(link.uid))
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(new_dir)), 1)
                    new_path = new_dir / "move.bin"
                    new_part = Path(str(new_path) + ".part")
                    new_meta = Path(str(new_path) + ".part.json")
                    new_meta_tmp = Path(str(new_path) + ".part.json.tmp")
                    self.assertEqual(Path(link.path), new_path)
                    self.assertTrue(new_part.exists())
                    self.assertTrue(new_meta.exists())
                    self.assertTrue(new_meta_tmp.exists())
                    self.assertFalse(old_part.exists())
                    self.assertFalse(old_meta.exists())
                    self.assertFalse(old_meta_tmp.exists())
                    self.assertFalse(old_path.exists())
                    self.assertIn(str(new_path), manager._taken_paths)
                    self.assertNotIn(str(old_path), manager._taken_paths)
                    self.assertIn(str(new_dir.resolve()),
                                  manager._remembered_roots)

                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(new_path.read_bytes(), payload)
                    self.assertFalse(new_part.exists())
                    self.assertFalse(new_meta.exists())
                    self.assertFalse(old_path.exists())
                finally:
                    manager.shutdown()

    def test_change_link_location_pauses_active_download_moves_partial_and_resumes(self):
        payload = bytes(range(256)) * 4096 + b"active-move"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            first_dir = root / "first"
            new_dir = root / "chosen"
            new_dir.mkdir()
            settings = Settings(download_dir=str(first_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("ActiveMove")
                    link = manager.add_link(
                        package, url=server.url("/slow.bin"), name="slow.bin",
                        size=len(payload))
                    old_path = Path(link.path)
                    old_part = Path(link.path + ".part")
                    old_meta = Path(link.path + ".part.json")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.ACTIVE
                                 and old_part.exists()
                                 and link.downloaded >= len(payload) // 2),
                    )
                    self.assertTrue(manager.can_change_location(link.uid))
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(new_dir)), 1)
                    # The job stops before any file moves; the path stays put
                    # until its thread has ended.
                    self.assertEqual(link.state, State.PAUSED)
                    self.assertEqual(Path(link.path), old_path)
                    self.assertTrue(old_part.exists())

                    new_path = new_dir / "slow.bin"
                    new_part = Path(str(new_path) + ".part")
                    new_meta = Path(str(new_path) + ".part.json")
                    self._wait_until(
                        manager,
                        lambda: (Path(link.path) == new_path
                                 and new_part.exists()),
                    )
                    self.assertFalse(old_part.exists())
                    self.assertFalse(old_meta.exists())
                    self.assertEqual(link.state, State.ACTIVE)
                    self.assertIn(link.uid, manager._threads)

                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(new_path.read_bytes(), payload)
                    self.assertFalse(new_part.exists())
                    self.assertFalse(new_meta.exists())
                    self.assertFalse(old_path.exists())
                    # Resume after the move must reuse the moved partial data.
                    self.assertLess(server.served(), len(payload) * 7 // 5)
                finally:
                    manager.shutdown()

    def test_pinned_active_move_ignores_global_folder_change_while_pending(self):
        payload = bytes(range(256)) * 2048 + b"pending-pin"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            first_dir = root / "first"
            chosen = root / "chosen"
            later = root / "later"
            chosen.mkdir()
            settings = Settings(download_dir=str(first_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("PendingPin")
                    link = manager.add_link(
                        package, url=server.url("/slow.bin"), name="slow.bin",
                        size=len(payload))
                    old_path = Path(link.path)
                    old_part = Path(str(old_path) + ".part")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.ACTIVE
                                 and link.downloaded >= len(payload) // 2),
                    )
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(chosen)), 1)
                    settings.download_dir = str(later)
                    manager.tick()
                    new_path = chosen / "slow.bin"
                    self._wait_until(
                        manager,
                        lambda: (Path(link.path) == new_path
                                 and Path(str(new_path) + ".part").exists()),
                    )
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(Path(link.path), new_path)
                    self.assertEqual(link.folder, str(chosen))
                    self.assertEqual(new_path.read_bytes(), payload)
                    self.assertFalse(old_part.exists())
                    self.assertFalse(old_path.exists())
                    self.assertFalse((later / "slow.bin").exists())
                finally:
                    manager.shutdown()

    def test_change_link_location_active_pause_keeps_moved_partial_paused(self):
        payload = bytes(range(256)) * 4096 + b"paused-move"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            first_dir = root / "first"
            new_dir = root / "chosen"
            new_dir.mkdir()
            settings = Settings(download_dir=str(first_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("PauseMove")
                    link = manager.add_link(
                        package, url=server.url("/slow.bin"), name="slow.bin",
                        size=len(payload))
                    old_path = Path(link.path)
                    old_part = Path(link.path + ".part")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.ACTIVE
                                 and link.downloaded >= len(payload) // 2),
                    )
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(new_dir)), 1)
                    manager.pause_links([link.uid])
                    new_path = new_dir / "slow.bin"
                    new_part = Path(str(new_path) + ".part")
                    new_meta = Path(str(new_path) + ".part.json")
                    self._wait_until(
                        manager,
                        lambda: (Path(link.path) == new_path
                                 and link.state == State.PAUSED
                                 and link.uid not in manager._threads),
                    )
                    self.assertFalse(old_part.exists())
                    self.assertFalse(old_path.exists())
                    self.assertTrue(new_part.exists())
                    self.assertTrue(new_meta.exists())

                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(new_path.read_bytes(), payload)
                    self.assertFalse(new_part.exists())
                    self.assertFalse(new_meta.exists())
                    self.assertFalse(old_part.exists())
                finally:
                    manager.shutdown()

    def test_change_link_location_stop_during_pending_move_holds_link_queued(self):
        payload = bytes(range(256)) * 4096 + b"stop-move"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            first_dir = root / "first"
            new_dir = root / "chosen"
            new_dir.mkdir()
            settings = Settings(download_dir=str(first_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("StopMove")
                    link = manager.add_link(
                        package, url=server.url("/slow.bin"), name="slow.bin",
                        size=len(payload))
                    old_path = Path(link.path)
                    old_part = Path(link.path + ".part")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.ACTIVE
                                 and old_part.exists()
                                 and link.downloaded >= len(payload) // 2),
                    )
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(new_dir)), 1)
                    self.assertEqual(link.state, State.PAUSED)
                    manager.stop_links([link.uid])
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertIn(link.uid, manager._stopped)

                    new_path = new_dir / "slow.bin"
                    new_part = Path(str(new_path) + ".part")
                    self._wait_until(
                        manager,
                        lambda: (Path(link.path) == new_path
                                 and new_part.exists()
                                 and link.uid not in manager._threads),
                    )
                    # Stop cleared auto-resume: the moved link waits Queued.
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertIn(link.uid, manager._stopped)
                    self.assertFalse(old_part.exists())
                    self.assertFalse(old_path.exists())

                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(new_path.read_bytes(), payload)
                    self.assertFalse(new_part.exists())
                    self.assertLess(server.served(), len(payload) * 7 // 5)
                finally:
                    manager.shutdown()

    def test_change_link_location_after_stop_keeps_queued_hold(self):
        payload = bytes(range(256)) * 4096 + b"stop-then-move"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            first_dir = root / "first"
            new_dir = root / "chosen"
            new_dir.mkdir()
            settings = Settings(download_dir=str(first_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("StopThenMove")
                    link = manager.add_link(
                        package, url=server.url("/slow.bin"), name="slow.bin",
                        size=len(payload))
                    old_path = Path(link.path)
                    old_part = Path(link.path + ".part")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.ACTIVE
                                 and old_part.exists()
                                 and link.downloaded >= len(payload) // 2),
                    )
                    manager.stop_links([link.uid])
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertIn(link.uid, manager._jobs)
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(new_dir)), 1)
                    # The Stop hold and Queued state survive while the old job
                    # winds down; the link must not be demoted to Paused.
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertIn(link.uid, manager._stopped)
                    self.assertIn(link.uid, manager._pending_moves)

                    new_path = new_dir / "slow.bin"
                    new_part = Path(str(new_path) + ".part")
                    self._wait_until(
                        manager,
                        lambda: (Path(link.path) == new_path
                                 and new_part.exists()
                                 and link.uid not in manager._threads),
                    )
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertIn(link.uid, manager._stopped)
                    self.assertFalse(old_part.exists())

                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(new_path.read_bytes(), payload)
                    self.assertLess(server.served(), len(payload) * 7 // 5)
                finally:
                    manager.shutdown()

    def test_change_link_location_to_current_folder_pins_and_waits_for_finalising_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default_dir = root / "downloads"
            other_dir = root / "other"
            other_dir.mkdir()
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(default_dir))
                manager._running = False
                try:
                    package = manager.add_package("Current")
                    link = manager.add_link(
                        package, url="https://example.test/a.bin", name="a.bin",
                        skip_duplicates=False)
                    link.state = State.QUEUED
                    current_dir = Path(link.path).parent
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(current_dir)), 0)
                    self.assertEqual(link.folder, str(current_dir))
                    manager.settings.download_dir = str(root / "later")
                    manager.tick()
                    self.assertEqual(Path(link.path), current_dir / "a.bin")

                    class _FinalisingJob:
                        finalising = True
                        completed = None

                    # Choosing the current folder while an active move waits on
                    # a finalising job must keep the resume pending until the
                    # job settles, not queue over it and discard its result.
                    link.state = State.ACTIVE
                    link.folder = ""
                    manager._pending_moves[link.uid] = (other_dir, True)
                    manager._jobs[link.uid] = _FinalisingJob()
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(current_dir)), 0)
                    self.assertEqual(link.state, State.ACTIVE)
                    self.assertEqual(manager._pending_moves.get(link.uid),
                                     (Path(os.path.abspath(current_dir)), True))
                    self.assertEqual(link.folder, str(current_dir))
                    # If the finalising job stops without a result, the link
                    # resumes in its pinned folder after the thread is gone.
                    manager._jobs.pop(link.uid, None)
                    link.state = State.PAUSED
                    manager.tick()
                    self.assertNotIn(link.uid, manager._pending_moves)
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertEqual(Path(link.path), current_dir / "a.bin")

                    # A finished download in the chosen folder is dropped
                    # without a false "finished before it could change" note.
                    messages: list[str] = []
                    manager.logMessage.connect(
                        lambda level, message: messages.append(message))
                    link.state = State.ACTIVE
                    manager._pending_moves[link.uid] = (other_dir, True)
                    manager._jobs[link.uid] = _FinalisingJob()
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(current_dir)), 0)
                    manager._jobs.pop(link.uid, None)
                    link.state = State.FINISHED
                    manager.tick()
                    self.assertNotIn(link.uid, manager._pending_moves)
                    self.assertFalse(
                        [message for message in messages
                         if "change location" in message])
                finally:
                    manager.shutdown()

    def test_global_folder_change_avoids_existing_partial_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first"
            later = root / "later"
            settings = Settings(download_dir=str(first))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first), settings)
                try:
                    package = manager.add_package("Pkg")
                    link = manager.add_link(
                        package, url="https://example.test/a.bin", name="a.bin",
                        skip_duplicates=False)
                    link.state = State.PAUSED
                    old_path = Path(link.path)
                    old_part = Path(str(old_path) + ".part")
                    old_part.parent.mkdir(parents=True, exist_ok=True)
                    old_part.write_bytes(b"old partial")
                    orphan = later / "Pkg" / "a.bin.part"
                    orphan.parent.mkdir(parents=True, exist_ok=True)
                    orphan.write_bytes(b"orphan partial")
                    settings.download_dir = str(later)
                    self.assertTrue(manager.sync_download_dir())
                    target = later / "Pkg" / "a (1).bin"
                    self.assertEqual(Path(link.path), target)
                    self.assertEqual(Path(str(target) + ".part").read_bytes(),
                                     b"old partial")
                    self.assertFalse(old_part.exists())
                    self.assertEqual(orphan.read_bytes(), b"orphan partial")
                finally:
                    manager.shutdown()

    def test_pending_move_preserves_failed_and_retry_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first"
            chosen = root / "chosen"
            chosen.mkdir()
            settings = Settings(download_dir=str(first))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first), settings)
                manager._running = False
                try:
                    package = manager.add_package("RetryState")
                    queued = manager.add_link(
                        package, url="https://example.test/q.bin", name="q.bin",
                        skip_duplicates=False)
                    failed = manager.add_link(
                        package, url="https://example.test/f.bin", name="f.bin",
                        skip_duplicates=False)
                    queued.state = State.QUEUED
                    queued.meta.update({"attempts": 2, "auto_retry": True,
                                        "next_try": time.time() + 120})
                    failed.state = State.FAILED
                    failed.error = "HTTP 404"
                    # A pending move with resume=True whose old job failed
                    # must keep the retry delay or terminal failure decision.
                    manager._pending_moves[queued.uid] = (chosen, True)
                    manager._pending_moves[failed.uid] = (chosen, True)
                    manager._process_pending_moves()
                    self.assertEqual(Path(queued.path), chosen / "q.bin")
                    self.assertEqual(queued.state, State.QUEUED)
                    self.assertEqual(queued.meta.get("attempts"), 2)
                    self.assertTrue(queued.meta.get("auto_retry"))
                    self.assertGreater(queued.meta.get("next_try", 0),
                                       time.time() + 60)
                    self.assertEqual(Path(failed.path), chosen / "f.bin")
                    self.assertEqual(failed.state, State.FAILED)
                    self.assertEqual(failed.error, "HTTP 404")
                finally:
                    manager.shutdown()

    def test_change_location_same_folder_via_symlink_keeps_partial_and_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            real.mkdir()
            alias = root / "alias"
            alias.symlink_to(real, target_is_directory=True)
            default = root / "downloads"
            settings = Settings(download_dir=str(default))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(default), settings)
                manager._running = False
                try:
                    package = manager.add_package("Links", folder=str(real))
                    link = manager.add_link(
                        package, url="https://example.test/a.bin", name="a.bin",
                        skip_duplicates=False)
                    part = Path(str(link.path) + ".part")
                    part.write_bytes(b"partial")
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(alias)), 0)
                    self.assertEqual(link.path, str(real / "a.bin"))
                    self.assertEqual(link.folder, str(alias))
                    self.assertEqual(part.read_bytes(), b"partial")
                    self.assertEqual([entry.name for entry in real.iterdir()],
                                     ["a.bin.part"])
                finally:
                    manager.shutdown()

    def test_global_folder_change_via_symlink_alias_keeps_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            real.mkdir()
            alias = root / "alias"
            alias.symlink_to(real, target_is_directory=True)
            settings = Settings(download_dir=str(real))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(real), settings)
                manager._running = False
                try:
                    package = manager.add_package("Pkg")
                    paused = manager.add_link(
                        package, url="https://example.test/a.bin", name="a.bin",
                        skip_duplicates=False)
                    paused.state = State.PAUSED
                    part = Path(str(paused.path) + ".part")
                    part.parent.mkdir(parents=True, exist_ok=True)
                    part.write_bytes(b"partial")
                    unverified = manager.add_link(
                        package, url="https://example.test/b.bin", name="b.bin",
                        skip_duplicates=False)
                    unverified.state = State.UNVERIFIED
                    Path(unverified.path).write_bytes(b"existing")
                    old_a = Path(paused.path)
                    old_b = Path(unverified.path)
                    settings.download_dir = str(alias)
                    self.assertFalse(manager.sync_download_dir())
                    self.assertEqual(Path(paused.path), old_a)
                    self.assertEqual(Path(unverified.path), old_b)
                    self.assertEqual(part.read_bytes(), b"partial")
                    self.assertEqual(Path(unverified.path).read_bytes(), b"existing")
                    self.assertEqual(
                        sorted(entry.name for entry in (real / "Pkg").iterdir()),
                        ["a.bin.part", "b.bin"])
                finally:
                    manager.shutdown()

    def test_change_location_skips_broken_symlink_and_reserved_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default = root / "downloads"
            dest = root / "dest"
            dest.mkdir()
            settings = Settings(download_dir=str(default))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(default), settings)
                manager._running = False
                try:
                    package = manager.add_package("Pkg")
                    # Another queued link owns dest/a.bin.part, though it has
                    # no file on disk yet.
                    other = manager.add_link(
                        package, url="https://example.test/a.bin.part",
                        name="a.bin.part", skip_duplicates=False)
                    self.assertEqual(
                        manager.change_link_location([other.uid], str(dest)), 1)
                    self.assertEqual(Path(other.path), dest / "a.bin.part")
                    broken = dest / "a (1).bin"
                    broken.symlink_to(dest / "missing")
                    moving = manager.add_link(
                        package, url="https://example.test/a.bin", name="a.bin",
                        skip_duplicates=False)
                    old_part = Path(str(moving.path) + ".part")
                    old_part.parent.mkdir(parents=True, exist_ok=True)
                    old_part.write_bytes(b"partial")
                    self.assertEqual(
                        manager.change_link_location([moving.uid], str(dest)), 1)
                    target = dest / "a (2).bin"
                    self.assertEqual(Path(moving.path), target)
                    self.assertEqual(Path(str(target) + ".part").read_bytes(),
                                     b"partial")
                    self.assertFalse(old_part.exists())
                    self.assertTrue(broken.is_symlink())
                    self.assertEqual(Path(other.path), dest / "a.bin.part")
                    self.assertFalse((dest / "a.bin").exists())
                finally:
                    manager.shutdown()

    def test_move_partials_rolls_back_when_a_later_move_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_path = root / "old" / "a.bin"
            new_path = root / "new" / "a.bin"
            old_path.parent.mkdir(parents=True)
            old_part = Path(str(old_path) + ".part")
            old_part.write_bytes(b"partial")
            old_temp = Path(str(old_path) + ".temp")
            old_temp.mkdir()
            (old_temp / "chunk").write_bytes(b"chunk")
            real_move = shutil.move
            calls = []

            def flaky_move(source, target):
                calls.append((Path(source), Path(target)))
                if len(calls) == 2:
                    raise OSError("blocked move")
                return real_move(source, target)

            with mock.patch("jdlite.manager.shutil.move", side_effect=flaky_move):
                self.assertFalse(DownloadManager._move_partials(
                    str(old_path), new_path, "http"))
            self.assertEqual(len(calls), 3)
            self.assertEqual(old_part.read_bytes(), b"partial")
            self.assertEqual((old_temp / "chunk").read_bytes(), b"chunk")
            self.assertFalse(Path(str(new_path) + ".part").exists())
            self.assertFalse(Path(str(new_path) + ".temp").exists())

    def test_change_link_location_moves_active_ytdlp_partial_and_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_dir = root / "first"
            new_dir = root / "chosen"
            new_dir.mkdir()
            fake = root / "yt-dlp"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys, time\n"
                "args = sys.argv[1:]\n"
                "output = args[args.index('-o') + 1]\n"
                "part = output + '.part'\n"
                "state = output + '.ytdl'\n"
                "if os.path.exists(part) and os.path.getsize(part) >= 20000:\n"
                "    with open(output, 'wb') as handle:\n"
                "        handle.write(b'resumed-media')\n"
                "    os.unlink(part)\n"
                "    if os.path.exists(state):\n"
                "        os.unlink(state)\n"
                "    print('@@JDLITE@@11|11|0|0', flush=True)\n"
                "    sys.exit(0)\n"
                "with open(part, 'wb') as handle:\n"
                "    handle.write(b'x' * 20000)\n"
                "with open(state, 'wb') as handle:\n"
                "    handle.write(b'state')\n"
                "while True:\n"
                "    print('@@JDLITE@@10000|20000|100|1', flush=True)\n"
                "    time.sleep(0.05)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            settings = Settings(download_dir=str(first_dir))
            settings.ytdlp_path = str(fake)
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("ActiveMedia")
                    link = manager.add_link(
                        package, url="https://example.com/watch",
                        name="clip.mp4", engine="ytdlp")
                    old_path = Path(link.path)
                    old_part = Path(str(old_path) + ".part")
                    old_state = Path(str(old_path) + ".ytdl")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.ACTIVE
                                 and old_part.exists()
                                 and old_state.exists()),
                    )
                    self.assertTrue(manager.can_change_location(link.uid))
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(new_dir)), 1)
                    self.assertEqual(link.state, State.PAUSED)
                    self.assertEqual(Path(link.path), old_path)

                    new_path = new_dir / "clip.mp4"
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FINISHED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(Path(link.path), new_path)
                    self.assertEqual(new_path.read_bytes(), b"resumed-media")
                    self.assertFalse(old_part.exists())
                    self.assertFalse(old_state.exists())
                    self.assertFalse(Path(str(new_path) + ".part").exists())
                    self.assertFalse(Path(str(new_path) + ".ytdl").exists())
                finally:
                    manager.shutdown()

    def test_changed_location_stays_when_global_download_folder_changes_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_dir = root / "first"
            chosen = root / "chosen"
            later = root / "later"
            final = root / "final"
            chosen.mkdir()
            store = root / "downloads.json"
            settings = Settings(download_dir=str(first_dir))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("Pinned")
                    moved = manager.add_link(
                        package, url="https://example.com/moved.bin",
                        name="moved.bin", skip_duplicates=False)
                    queued = manager.add_link(
                        package, url="https://example.com/queued.bin",
                        name="queued.bin", skip_duplicates=False)
                    other = manager.add_link(
                        package, url="https://example.com/other.bin",
                        name="other.bin", skip_duplicates=False)
                    moved.state = State.PAUSED
                    queued.state = State.QUEUED
                    other.state = State.PAUSED
                    moved_part = Path(moved.path + ".part")
                    moved_part.parent.mkdir(parents=True, exist_ok=True)
                    moved_part.write_bytes(b"chosen partial")
                    self.assertEqual(
                        manager.change_link_location(
                            [moved.uid, queued.uid], str(chosen)), 2)
                    pinned_path = chosen / "moved.bin"
                    pinned_part = Path(str(pinned_path) + ".part")
                    self.assertEqual(Path(moved.path), pinned_path)
                    self.assertEqual(moved.folder, str(chosen))
                    self.assertEqual(Path(queued.path), chosen / "queued.bin")
                    self.assertEqual(queued.folder, str(chosen))
                    self.assertTrue(pinned_part.exists())
                    # Renaming the link keeps its chosen folder.
                    self.assertTrue(manager.rename_link(queued.uid, "renamed.bin"))
                    self.assertEqual(Path(queued.path), chosen / "renamed.bin")
                    self.assertEqual(queued.folder, str(chosen))

                    settings.download_dir = str(later)
                    manager._running = False
                    manager.tick()
                    self.assertEqual(Path(moved.path), pinned_path)
                    self.assertTrue(pinned_part.exists())
                    self.assertFalse(moved_part.exists())
                    self.assertEqual(Path(queued.path),
                                     chosen / "renamed.bin")
                    self.assertEqual(Path(other.path),
                                     later / "Pinned" / "other.bin")
                    self.assertEqual(moved.folder, str(chosen))
                    manager.save()
                finally:
                    manager.shutdown()

                # The pinned folders survive a restart and a later change.
                restarted_settings = Settings(download_dir=str(final))
                manager = self._manager(str(later), restarted_settings)
                try:
                    saved_moved = manager.lookup(moved.uid)[1]
                    saved_queued = manager.lookup(queued.uid)[1]
                    saved_other = manager.lookup(other.uid)[1]
                    self.assertEqual(saved_moved.folder, str(chosen))
                    self.assertEqual(Path(saved_moved.path), pinned_path)
                    self.assertTrue(pinned_part.exists())
                    self.assertEqual(Path(saved_queued.path),
                                     chosen / "renamed.bin")
                    self.assertEqual(Path(saved_other.path),
                                     final / "Pinned" / "other.bin")
                finally:
                    manager.shutdown()

    def test_change_location_collision_ytdlp_and_state_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default_dir = root / "downloads"
            dest = root / "dest"
            other = root / "other"
            dest.mkdir()
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(default_dir))
                try:
                    package = manager.add_package("Pkg")
                    link = manager.add_link(
                        package, url="https://example.test/a.bin", name="a.bin",
                        skip_duplicates=False)
                    part = Path(link.path + ".part")
                    meta = Path(link.path + ".part.json")
                    part.parent.mkdir(parents=True, exist_ok=True)
                    part.write_bytes(b"partial")
                    meta.write_text("{}", encoding="utf-8")
                    (dest / "a.bin").write_bytes(b"existing")
                    (dest / "a (1).bin.part").write_bytes(b"other partial")
                    link.state = State.FAILED
                    link.error = "HTTP 403"
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(dest)), 1)
                    target = dest / "a (2).bin"
                    self.assertEqual(Path(link.path), target)
                    self.assertTrue(Path(str(target) + ".part").exists())
                    self.assertTrue(Path(str(target) + ".part.json").exists())
                    self.assertEqual((dest / "a.bin").read_bytes(), b"existing")
                    self.assertEqual((dest / "a (1).bin.part").read_bytes(),
                                     b"other partial")
                    self.assertFalse(part.exists())
                    self.assertFalse(meta.exists())
                    self.assertEqual(link.error, "HTTP 403")
                    # Choosing the same folder again changes nothing.
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(dest)), 0)
                    # Finished links stay on their current path.
                    link.state = State.FINISHED
                    self.assertFalse(manager.can_change_location(link.uid))
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(other)), 0)
                    # An active link moves and queues to resume in the new folder.
                    active_dir = root / "active"
                    active_dir.mkdir()
                    link.state = State.ACTIVE
                    self.assertTrue(manager.can_change_location(link.uid))
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(active_dir)), 1)
                    self.assertEqual(Path(link.path), active_dir / "a.bin")
                    self.assertEqual(link.state, State.QUEUED)
                    self.assertTrue((active_dir / "a.bin.part").exists())
                    self.assertTrue((active_dir / "a.bin.part.json").exists())
                    # A queued link without temp files still gets the new path.
                    self.assertEqual(
                        manager.change_link_location([link.uid], str(other)), 1)
                    self.assertEqual(Path(link.path), other / "a.bin")
                    self.assertTrue(manager.can_change_location(link.uid))

                    # yt-dlp format streams and state move beside the new name.
                    media = manager.add_link(
                        package, url="https://example.test/media",
                        name="movie.mp4", engine="ytdlp",
                        skip_duplicates=False)
                    media_dir = root / "media-dest"
                    media_dir.mkdir()
                    old_media_dir = Path(media.path).parent
                    old_media_dir.mkdir(parents=True, exist_ok=True)
                    stream = old_media_dir / "movie.f137.mp4"
                    stream_part = old_media_dir / "movie.f137.mp4.part"
                    state_file = old_media_dir / "movie.mp4.ytdl"
                    stream.write_bytes(b"format stream")
                    stream_part.write_bytes(b"partial stream")
                    state_file.write_bytes(b"state")
                    self.assertEqual(
                        manager.change_link_location([media.uid], str(media_dir)), 1)
                    self.assertEqual(Path(media.path), media_dir / "movie.mp4")
                    self.assertEqual(
                        (media_dir / "movie.f137.mp4").read_bytes(),
                        b"format stream")
                    self.assertEqual(
                        (media_dir / "movie.f137.mp4.part").read_bytes(),
                        b"partial stream")
                    self.assertTrue((media_dir / "movie.mp4.ytdl").exists())
                    self.assertFalse(stream.exists())
                    self.assertFalse(stream_part.exists())
                    self.assertFalse(state_file.exists())
                finally:
                    manager.shutdown()

    def test_failed_ytdlp_job_keeps_temp_until_manually_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "yt-dlp"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "args = sys.argv[1:]\n"
                "output = args[args.index('-o') + 1]\n"
                "with open(output + '.part', 'wb') as handle:\n"
                "    handle.write(b'partial media')\n"
                "print('ERROR: connection reset by peer')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            settings = Settings(download_dir=str(root))
            settings.ytdlp_path = str(fake)
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"), \
                    mock.patch("jdlite.manager.FILE_RETRIES", 0):
                manager = self._manager(str(root), settings)
                try:
                    package = manager.add_package("Media")
                    link = manager.add_link(
                        package, url="https://example.com/watch",
                        name="clip.mp4", engine="ytdlp")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.FAILED
                                 and link.uid not in manager._threads),
                        timeout=20,
                    )
                    part = Path(link.path + ".part")
                    self.assertTrue(part.exists(),
                                    "a failed yt-dlp job must keep its partial file")
                    self.assertEqual(manager.remove_finished(), 0)
                    self.assertIsNotNone(manager.lookup(link.uid),
                                         "the failed download must stay in the list")
                    self.assertTrue(part.exists())

                    manager.remove_links([link.uid])
                    self.assertIsNone(manager.lookup(link.uid))
                    self.assertFalse(part.exists(),
                                     "manual removal deletes the failed temp file")
                finally:
                    manager.shutdown()

    def test_temp_matching_does_not_claim_similarly_named_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=Path(tmp) / "downloads.json"):
                manager = self._manager(tmp)
                try:
                    package = manager.add_package("Pkg")
                    watch = manager.add_link(
                        package, url="https://example.com/watch", name="watch",
                        engine="ytdlp")
                    watch_part = Path(watch.path + ".mp4.part")
                    unrelated = Path(watch.path + ".extra.part")
                    watch_part.parent.mkdir(parents=True, exist_ok=True)
                    watch_part.write_bytes(b"own partial")
                    unrelated.write_bytes(b"not this download")
                    manager.remove_links([watch.uid])
                    self.assertFalse(watch_part.exists())
                    self.assertTrue(unrelated.exists(),
                                    "watch.extra.part is not yt-dlp temp data for watch")

                    # The older link's completed stream still moves when the
                    # destination itself moves to another folder.
                    old_dir = Path(tmp)
                    new_dir = Path(tmp) / "moved"
                    media_pkg = manager.add_package("Pkg")
                    media = manager.add_link(
                        media_pkg, url="https://example.com/media", name="movie.mp4",
                        engine="ytdlp")
                    media.state = State.FAILED
                    stem = Path(media.path).stem
                    stream = old_dir / "Pkg" / f"{stem}.f137.mp4"
                    stream.write_bytes(b"video stream")
                    manager.settings.download_dir = str(new_dir)
                    manager._running = False
                    manager.tick()
                    self.assertEqual(Path(media.path), new_dir / "Pkg" / "movie.mp4")
                    moved_stream = new_dir / "Pkg" / f"{stem}.f137.mp4"
                    self.assertFalse(stream.exists())
                    self.assertEqual(moved_stream.read_bytes(), b"video stream")
                finally:
                    manager.shutdown()

    def test_blocked_partial_move_retries_on_later_tick(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_dir = root / "first"
            second_dir = root / "second"
            settings = Settings(download_dir=str(first_dir))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("Blocked")
                    link = manager.add_link(
                        package, url="https://example.com/blocked.bin",
                        name="blocked.bin")
                    link.state = State.PAUSED
                    old_path = Path(link.path)
                    old_part = Path(link.path + ".part")
                    old_part.parent.mkdir(parents=True, exist_ok=True)
                    old_part.write_bytes(b"partial")
                    new_path = second_dir / "Blocked" / "blocked.bin"

                    settings.download_dir = str(second_dir)
                    manager._running = False
                    with mock.patch.object(manager, "_move_partials",
                                           return_value=False) as move:
                        manager.tick()
                        self.assertTrue(move.called)
                    self.assertEqual(Path(link.path), old_path)
                    self.assertTrue(old_part.exists())
                    self.assertFalse(Path(str(new_path) + ".part").exists())

                    manager.tick()
                    self.assertEqual(Path(link.path), new_path)
                    self.assertTrue(Path(str(new_path) + ".part").exists())
                    self.assertFalse(old_part.exists())
                finally:
                    manager.shutdown()

    def test_changing_download_dir_retargets_pending_links_and_keeps_custom(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_dir = root / "downloads-one"
            second_dir = root / "documents" / "files"
            custom_dir = root / "custom-place"
            settings = Settings(download_dir=str(first_dir))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    default_pkg = manager.add_package("Default")
                    default_link = manager.add_link(
                        default_pkg, url="https://example.com/a.bin", name="a.bin")
                    _pkg, _, absolute_uids = manager.add_from_grab(
                        "Custom", [{"url": "https://example.com/b.bin", "name": "b.bin"}],
                        folder=str(custom_dir))
                    absolute_link = manager.lookup(absolute_uids[0])[1]
                    _pkg, _, relative_uids = manager.add_from_grab(
                        "Relative", [{"url": "https://example.com/c.bin", "name": "c.bin"}],
                        folder="Extras")
                    relative_link = manager.lookup(relative_uids[0])[1]
                    finished_pkg = manager.add_package("Finished")
                    finished_link = manager.add_link(
                        finished_pkg, url="https://example.com/done.bin", name="done.bin")
                    finished_path = Path(finished_link.path)
                    finished_path.parent.mkdir(parents=True, exist_ok=True)
                    finished_path.write_bytes(b"done")
                    finished_link.state = State.FINISHED

                    default_part = Path(default_link.path + ".part")
                    default_meta = Path(default_link.path + ".part.json")
                    default_part.parent.mkdir(parents=True, exist_ok=True)
                    default_part.write_bytes(b"partial")
                    default_meta.write_text("{}", encoding="utf-8")
                    relative_part = Path(relative_link.path + ".part")
                    relative_part.parent.mkdir(parents=True, exist_ok=True)
                    relative_part.write_bytes(b"relative")
                    default_link.state = State.PAUSED
                    relative_link.state = State.PAUSED

                    settings.download_dir = str(second_dir)
                    manager._running = False
                    manager.tick()

                    self.assertEqual(Path(default_link.path),
                                     second_dir / "Default" / "a.bin")
                    self.assertEqual(Path(relative_link.path),
                                     second_dir / "Extras" / "c.bin")
                    self.assertEqual(Path(absolute_link.path), custom_dir / "b.bin")
                    self.assertEqual(Path(finished_link.path), finished_path)
                    self.assertFalse(default_part.exists())
                    self.assertFalse(default_meta.exists())
                    self.assertTrue(Path(default_link.path + ".part").exists())
                    self.assertTrue(Path(default_link.path + ".part.json").exists())
                    self.assertFalse(relative_part.exists())
                    self.assertTrue(Path(relative_link.path + ".part").exists())
                    saved = json.loads((root / "downloads.json").read_text())
                    self.assertEqual(saved["download_dir"], str(second_dir))
                finally:
                    manager.shutdown()

    def test_paused_partial_moves_on_folder_change_and_resumes(self):
        payload = bytes(range(256)) * 4096 + b"temp-location"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            first_dir = root / "first"
            second_dir = root / "second"
            settings = Settings(download_dir=str(first_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("Move")
                    link = manager.add_link(
                        package, url=server.url("/slow.bin"), name="slow.bin",
                        size=len(payload))
                    old_path = Path(link.path)
                    old_part = Path(link.path + ".part")
                    old_meta = Path(link.path + ".part.json")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: old_part.exists() and old_part.stat().st_size > 0,
                    )
                    self.assertEqual(link.state, State.ACTIVE)
                    manager.pause_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: (link.state == State.PAUSED
                                 and link.uid not in manager._threads),
                    )
                    self.assertTrue(old_part.exists())
                    self.assertTrue(old_meta.exists())

                    manager._running = False
                    settings.download_dir = str(second_dir)
                    manager.tick()
                    new_path = second_dir / "Move" / "slow.bin"
                    new_part = Path(link.path + ".part")
                    new_meta = Path(link.path + ".part.json")
                    self.assertEqual(Path(link.path), new_path)
                    self.assertTrue(new_part.exists())
                    self.assertTrue(new_meta.exists())
                    self.assertFalse(old_part.exists())
                    self.assertFalse(old_meta.exists())
                    self.assertFalse(old_path.exists())

                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: link.state in (State.FINISHED, State.FAILED),
                        timeout=20,
                    )
                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(new_path.read_bytes(), payload)
                    self.assertFalse(new_part.exists())
                    self.assertFalse(new_meta.exists())
                    self.assertFalse(old_path.exists())
                finally:
                    manager.shutdown()

    def test_active_download_moves_partial_after_folder_change_and_pause(self):
        payload = bytes(range(256)) * 4096 + b"deferred-move"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            first_dir = root / "first"
            second_dir = root / "second"
            settings = Settings(download_dir=str(first_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(first_dir), settings)
                try:
                    package = manager.add_package("Active")
                    link = manager.add_link(
                        package, url=server.url("/slow.bin"), name="slow.bin",
                        size=len(payload))
                    old_part = Path(link.path + ".part")
                    manager.start_links([link.uid])
                    self._wait_until(
                        manager,
                        lambda: old_part.exists() and old_part.stat().st_size > 0,
                    )
                    settings.download_dir = str(second_dir)
                    manager.tick()
                    self.assertEqual(Path(link.path), first_dir / "Active" / "slow.bin")
                    self.assertTrue(old_part.exists())

                    manager.pause_links([link.uid])
                    new_path = second_dir / "Active" / "slow.bin"
                    self._wait_until(
                        manager,
                        lambda: (Path(link.path) == new_path
                                 and Path(link.path + ".part").exists()
                                 and link.state == State.PAUSED),
                    )
                    self.assertFalse(old_part.exists())
                    manager.remove_links([link.uid])
                    self.assertFalse(Path(link.path + ".part").exists())
                finally:
                    manager.shutdown()

    def test_custom_folder_temp_files_stay_in_each_folder_until_removed(self):
        payload = bytes(range(256)) * 4096 + b"custom-folder"
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(payload, chunk_delay=0.03) as server:
            root = Path(tmp)
            default_dir = root / "downloads"
            first_folder = root / "documents" / "files"
            second_folder = root / "next-place"
            settings = Settings(download_dir=str(default_dir))
            settings.chunks_per_file = 1
            settings.max_concurrent = 1
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=root / "downloads.json"):
                manager = self._manager(str(default_dir), settings)
                try:
                    _pkg, _, first_uids = manager.add_from_grab(
                        "First", [{"url": server.url("/first.bin"),
                                   "name": "first.bin"}],
                        folder=str(first_folder))
                    first = manager.lookup(first_uids[0])[1]
                    first_part = Path(first.path + ".part")
                    manager.start_links([first.uid])
                    self._wait_until(
                        manager,
                        lambda: first_part.exists() and first_part.stat().st_size > 0,
                    )
                    self.assertEqual(first_part.parent, first_folder)
                    self.assertFalse(default_dir.exists())
                    manager.pause_links([first.uid])
                    self._wait_until(
                        manager,
                        lambda: (first.state == State.PAUSED
                                 and first.uid not in manager._threads),
                    )
                    manager.remove_links([first.uid])
                    self.assertFalse(first_part.exists())
                    self.assertFalse(Path(first.path + ".part.json").exists())
                    self.assertEqual(list(first_folder.rglob("*.part")), [])
                    self.assertEqual(list(first_folder.rglob("*.part.json")), [])

                    _pkg, _, second_uids = manager.add_from_grab(
                        "Second", [{"url": server.url("/second.bin"),
                                    "name": "second.bin"}],
                        folder=str(second_folder))
                    second = manager.lookup(second_uids[0])[1]
                    second_part = Path(second.path + ".part")
                    manager.start_links([second.uid])
                    self._wait_until(
                        manager,
                        lambda: second_part.exists() and second_part.stat().st_size > 0,
                    )
                    self.assertEqual(second_part.parent, second_folder)
                    self.assertFalse(default_dir.exists())
                    manager.pause_links([second.uid])
                    self._wait_until(
                        manager,
                        lambda: (second.state == State.PAUSED
                                 and second.uid not in manager._threads),
                    )
                    manager.remove_links([second.uid])
                    self.assertFalse(second_part.exists())
                    self.assertEqual(list(second_folder.rglob("*.part")), [])
                    self.assertEqual(list(second_folder.rglob("*.part.json")), [])
                    self.assertFalse(default_dir.exists())
                finally:
                    manager.shutdown()

    def test_restart_with_new_download_folder_retargets_paused_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_dir = root / "first"
            second_dir = root / "second"
            store = root / "downloads.json"
            settings = Settings(download_dir=str(first_dir))
            with mock.patch.object(DownloadManager, "_store_path",
                                   return_value=store):
                manager = self._manager(str(first_dir), settings)
                package = manager.add_package("Restart")
                link = manager.add_link(
                    package, url="https://example.com/restart.bin", name="restart.bin")
                link.state = State.PAUSED
                old_part = Path(link.path + ".part")
                old_meta = Path(link.path + ".part.json")
                old_part.parent.mkdir(parents=True, exist_ok=True)
                old_part.write_bytes(b"partial")
                old_meta.write_text("{}", encoding="utf-8")
                uid = link.uid
                manager.shutdown()

                new_settings = Settings(download_dir=str(second_dir))
                restored = self._manager(str(second_dir), new_settings)
                try:
                    restored_link = restored.lookup(uid)[1]
                    new_base = second_dir / "Restart" / "restart.bin"
                    self.assertEqual(Path(restored_link.path), new_base)
                    self.assertTrue(Path(str(new_base) + ".part").exists())
                    self.assertTrue(Path(str(new_base) + ".part.json").exists())
                    self.assertFalse(old_part.exists())
                    self.assertFalse(old_meta.exists())
                finally:
                    restored.shutdown()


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

    def test_clean_finished_keeps_failed_download_until_manual_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, _grabber):
                package = manager.add_package("Failed")
                link = manager.add_link(
                    package, url="https://example.com/part.bin", name="part.bin")
                link.state = State.FAILED
                link.error = "connection failed"
                part = Path(link.path + ".part")
                meta = Path(link.path + ".part.json")
                part.parent.mkdir(parents=True, exist_ok=True)
                part.write_bytes(b"partial data")
                meta.write_text("{}", encoding="utf-8")
                done_path = Path(tmp) / "done.bin"
                done_path.write_bytes(b"done")
                done = manager.add_link(
                    package, url="https://example.com/done.bin", name="done.bin")
                done.path = str(done_path)
                done.state = State.FINISHED
                window.tree.rebuild()
                self.app.processEvents()

                window._actions["clean"].trigger()
                self.app.processEvents()
                self.assertIsNone(manager.lookup(done.uid))
                self.assertIsNotNone(manager.lookup(link.uid))
                self.assertTrue(part.exists())
                self.assertTrue(meta.exists())
                self.assertIn(link.uid, window.tree._link_items)

                item = window.tree._link_items[link.uid]
                window.tree.clearSelection()
                item.setSelected(True)
                self.app.processEvents()
                window._actions["remove"].trigger()
                self.app.processEvents()
                self.assertIsNone(manager.lookup(link.uid))
                self.assertFalse(part.exists())
                self.assertFalse(meta.exists())

    def test_clean_errors_button_follows_clean_finished_and_removes_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._window(tmp) as (window, manager, _grabber):
                package = manager.add_package("Errors")
                failed = manager.add_link(
                    package, url="https://example.com/failed.bin", name="failed.bin")
                failed.state = State.FAILED
                failed.error = "connection failed"
                part = Path(failed.path + ".part")
                meta = Path(failed.path + ".part.json")
                meta_tmp = Path(failed.path + ".part.json.tmp")
                part.parent.mkdir(parents=True, exist_ok=True)
                part.write_bytes(b"partial data")
                meta.write_text("{}", encoding="utf-8")
                meta_tmp.write_bytes(b"")
                done_path = Path(tmp) / "done.bin"
                done_path.write_bytes(b"done")
                done = manager.add_link(
                    package, url="https://example.com/done.bin", name="done.bin")
                done.path = str(done_path)
                done.state = State.FINISHED
                orphan = Path(tmp) / "Pkg" / "orphan.gguf.part.json.tmp"
                orphan.parent.mkdir(parents=True, exist_ok=True)
                orphan.write_bytes(b"")
                final_payload = Path(tmp) / "Pkg" / "movie.mp4"
                final_payload.write_bytes(b"final")
                active_pkg = manager.add_package("Active")
                active = manager.add_link(
                    active_pkg, url="https://example.com/active.bin",
                    name="active.bin")
                active.state = State.ACTIVE
                active_temp = Path(active.path + ".part")
                active_temp.parent.mkdir(parents=True, exist_ok=True)
                active_temp.write_bytes(b"active partial")
                window.tree.rebuild()
                self.app.processEvents()

                buttons = {button.text(): button
                           for button in window.findChildren(QPushButton)
                           if button.text() in ("Clean finished", "Clean errors")}
                self.assertEqual(set(buttons), {"Clean finished", "Clean errors"})
                top = buttons["Clean finished"].parentWidget().layout().itemAt(0).layout()
                self.assertEqual(top.indexOf(buttons["Clean errors"]),
                                 top.indexOf(buttons["Clean finished"]) + 1)
                self.assertIn("clean_errors", window._actions)

                buttons["Clean errors"].click()
                deadline = time.monotonic() + 5
                while (window._clean_thread is not None
                       and time.monotonic() < deadline):
                    self.app.processEvents()
                    time.sleep(0.01)
                self.app.processEvents()
                self.assertIsNone(window._clean_thread,
                                  "the background sweep did not finish")
                self.assertIsNone(manager.lookup(failed.uid))
                self.assertFalse(part.exists())
                self.assertFalse(meta.exists())
                self.assertFalse(meta_tmp.exists())
                self.assertIsNotNone(manager.lookup(done.uid))
                self.assertTrue(done_path.exists())
                self.assertFalse(orphan.exists(),
                                 "Clean errors must remove orphaned .part.json.tmp")
                self.assertTrue(final_payload.exists())
                self.assertTrue(active_temp.exists())
                self.assertIsNotNone(manager.lookup(active.uid))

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

    def test_download_context_menu_changes_location_and_moves_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            new_dir = root / "chosen"
            new_dir.mkdir()
            with self._window(tmp) as (window, manager, _grabber):
                package = manager.add_package("Pkg")
                link = manager.add_link(
                    package, url="https://example.com/a.bin", name="a.bin",
                    skip_duplicates=False)
                link.state = State.PAUSED
                old_path = Path(link.path)
                old_part = Path(link.path + ".part")
                old_meta = Path(link.path + ".part.json")
                old_part.parent.mkdir(parents=True, exist_ok=True)
                old_part.write_bytes(b"partial")
                old_meta.write_text("{}", encoding="utf-8")
                window.tree.rebuild()
                window.show()
                self.app.processEvents()
                item = window.tree._link_items[link.uid]
                window.tree.clearSelection()
                item.setSelected(True)
                window.tree.scrollToItem(item)
                self.app.processEvents()
                labels = []

                def choose(menu, *_args, **_kwargs):
                    for action in menu.actions():
                        labels.append((action.text(), action.isEnabled()))
                    entry = next(action for action in menu.actions()
                                 if action.text() == "Change download location…")
                    entry.trigger()

                with mock.patch.object(QMenu, "exec", choose), \
                        mock.patch(
                            "jdlite.ui.mainwindow.QFileDialog.getExistingDirectory",
                            return_value=str(new_dir)) as picker:
                    window.tree._show_menu(
                        window.tree.visualItemRect(item).center())
                    self.app.processEvents()
                self.assertIn(("Change download location…", True), labels)
                picker.assert_called_once()
                self.assertEqual(picker.call_args.args[-1], str(old_path.parent))
                new_path = new_dir / "a.bin"
                self.assertEqual(Path(link.path), new_path)
                self.assertFalse(old_part.exists())
                self.assertFalse(old_meta.exists())
                self.assertTrue(Path(str(new_path) + ".part").exists())
                self.assertTrue(Path(str(new_path) + ".part.json").exists())
                self.assertIn(str(new_path), manager._taken_paths)
                self.assertNotIn(str(old_path), manager._taken_paths)

                # Active rows also offer the action.
                link.state = State.ACTIVE
                window.tree.rebuild()
                self.app.processEvents()
                item = window.tree._link_items[link.uid]
                window.tree.clearSelection()
                item.setSelected(True)
                window.tree.scrollToItem(item)
                self.app.processEvents()
                active_labels = []

                def inspect_active(menu, *_args, **_kwargs):
                    active_labels.extend((action.text(), action.isEnabled())
                                          for action in menu.actions())

                with mock.patch.object(QMenu, "exec", inspect_active):
                    window.tree._show_menu(
                        window.tree.visualItemRect(item).center())
                self.assertIn(("Change download location…", True), active_labels)

                # Finished rows show the action disabled.
                link.state = State.FINISHED
                window.tree.rebuild()
                self.app.processEvents()
                item = window.tree._link_items[link.uid]
                window.tree.clearSelection()
                item.setSelected(True)
                window.tree.scrollToItem(item)
                self.app.processEvents()
                disabled = []

                def inspect(menu, *_args, **_kwargs):
                    disabled.extend((action.text(), action.isEnabled())
                                    for action in menu.actions())

                with mock.patch.object(QMenu, "exec", inspect):
                    window.tree._show_menu(
                        window.tree.visualItemRect(item).center())
                self.assertIn(("Change download location…", False), disabled)

    def test_settings_dialog_download_folder_moves_pending_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first"
            second = Path(tmp) / "documents" / "files"
            settings = Settings(download_dir=str(first))

            class FakeDialog:
                DialogCode = QDialog.DialogCode

                def __init__(self, current, colors, parent=None):
                    self.updated = copy.copy(current)
                    self.updated.download_dir = str(second)

                def exec(self):
                    return QDialog.DialogCode.Accepted

            with self._window(tmp, settings=settings) as (window, manager, _grabber):
                package = manager.add_package("Pending")
                link = manager.add_link(package, url="https://example.com/pending.bin",
                                        name="pending.bin")
                self.assertEqual(Path(link.path), first / "Pending" / "pending.bin")
                with mock.patch("jdlite.ui.mainwindow.SettingsDialog", FakeDialog):
                    window._open_settings()
                self.assertEqual(window.settings.download_dir, str(second))
                self.assertEqual(Path(link.path), second / "Pending" / "pending.bin")
                self.assertIn(str(second / "Pending" / "pending.bin"), manager._taken_paths)
                self.assertNotIn(str(first / "Pending" / "pending.bin"),
                                 manager._taken_paths)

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
