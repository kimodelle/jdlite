"""The user-facing pause/stop actions at real completion boundaries.

The manager-level matrix lives in ``test_completion_matrix``.  This module
drives the same gated HttpJob instants through the real MainWindow actions and
the DownloadTree context menu, then checks what the row actually renders.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

# Isolate every XDG path before the application modules resolve them.
_TMP = Path(tempfile.mkdtemp(prefix="jdlite-ui-boundary-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent  # noqa: E402
from PyQt6.QtGui import QContextMenuEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication, QLabel, QMenu, QToolButton, QTreeWidget  # noqa: E402

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.archive import rar_tool_installed  # noqa: E402
from jdlite.config import Settings, UI_FILE  # noqa: E402
from jdlite.grabber import LinkGrabber  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.scheduler import Scheduler, ScheduleStore  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.store import write_json  # noqa: E402
from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.downloadview import (  # noqa: E402
    COL_COMMENT,
    COL_CONNECTIONS,
    COL_ETA,
    COL_FILE,
    COL_HOST,
    COL_PROGRESS,
    COL_STATUS,
    COLUMN_LAYOUT_VERSION,
    COLUMN_WIDTHS,
    HEADERS,
    PROGRESS_ROLE,
    SORT_ROLE,
)
from jdlite.ui.mainwindow import MainWindow  # noqa: E402
from jdlite.ui.settings_dialog import SettingsDialog  # noqa: E402
from jdlite.ui.widgets import human_progress  # noqa: E402

from server import LocalServer  # noqa: E402

try:
    import test_completion_matrix as _matrix  # noqa: E402
except ImportError:  # ``python -m unittest tests.test_ui_boundary``
    import tests.test_completion_matrix as _matrix  # noqa: E402


class UiCompletionBoundaryTest(unittest.TestCase):
    """Exercise the toolbar QActions and the row menu at the existing gates."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("hello.txt", b"extracted")
        cls.archive_payload = buffer.getvalue()
        # The matrix helpers own the assertions for files and completion; reuse
        # their object without rerunning their 148-case matrix.
        cls.matrix = _matrix.CompletionBoundaryMatrixTest(
            "test_late_events_cannot_revive_a_finished_link")
        cls.matrix.archive_payload = cls.archive_payload

    @contextmanager
    def _window(self, download_dir: str, config: Path, *, archive: bool):
        config.mkdir(parents=True, exist_ok=True)
        settings = Settings(download_dir=download_dir)
        settings.max_concurrent = 1
        settings.chunks_per_file = 2
        settings.auto_extract = archive
        settings.extract_delete_archive = False
        settings.extract_subfolder = True
        settings.tray_enabled = False
        settings.clipboard_monitor = False
        settings.close_to_tray = False

        with (mock.patch("jdlite.manager.config_dir", return_value=config),
              mock.patch("jdlite.ui.mainwindow.config_dir", return_value=config)):
            accounts = AccountStore(Path(download_dir) / "accounts.json")
            stats = StatsTracker()
            manager = DownloadManager(settings, accounts, stats)
            grabber = LinkGrabber(settings, accounts)
            scheduler = Scheduler(ScheduleStore(config / "schedule.json"))
            colors = apply_theme(self.app, "dark")
            window = MainWindow(settings, accounts, stats, manager, grabber,
                                scheduler, colors)
            window.show()
            self.app.processEvents()
            try:
                yield window, manager
            finally:
                window._ui_timer.stop()
                grabber.stop()
                manager.shutdown()
                window.hide()
                window.deleteLater()
                self.app.processEvents()
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    @staticmethod
    def _row(window: MainWindow, uid: str):
        item = window.tree._link_items.get(uid)
        if item is None:
            raise AssertionError("the link has no rendered tree row")
        return item

    def _rendered(self, window: MainWindow, uid: str) -> tuple[str, dict]:
        item = self._row(window, uid)
        data = item.data(COL_PROGRESS, PROGRESS_ROLE)
        if not isinstance(data, dict):
            raise AssertionError("the progress cell has no rendered progress data")
        return item.text(COL_STATUS), data

    def _assert_progress_text(self, window: MainWindow, link, where: str) -> dict:
        _status, data = self._rendered(window, link.uid)
        expected = ("streaming" if link.state == State.ACTIVE
                    and link.progress is None else human_progress(link.progress))
        self.assertEqual(data.get("progress"), link.progress,
                         f"{where}: rendered progress data is stale")
        self.assertEqual(data.get("text"), expected,
                         f"{where}: rendered progress text is stale")
        return data

    def _assert_row_not_demoted(self, window: MainWindow, link, where: str) -> tuple[str, dict]:
        status, data = self._rendered(window, link.uid)
        lowered = status.lower()
        for word in ("paused", "queued", "stopped", "unverified", "file exists"):
            self.assertNotIn(word, lowered,
                             f"{where}: row rendered {status!r}")
        self._assert_progress_text(window, link, where)
        return status, data

    def _assert_finished_row(self, window: MainWindow, link) -> None:
        status, data = self._rendered(window, link.uid)
        self.assertEqual(status, "Finished",
                         f"finished row rendered {status!r}")
        self.assertEqual(data.get("progress"), 1.0,
                         "a finished row must show complete progress")
        self.assertEqual(data.get("text"), "100%")

    def _invoke(self, window: MainWindow, uid: str, action: str) -> None:
        """Trigger exactly what the toolbar or the selected row's menu triggers."""
        manager = window.manager
        if action == "pause_all":
            with mock.patch.object(manager, "pause_all",
                                   wraps=manager.pause_all) as called:
                window._actions["pause"].trigger()
            self.assertEqual(called.call_count, 1,
                             "the Pause toolbar action did not reach the manager")
            return
        if action == "stop_all":
            with mock.patch.object(manager, "stop_all",
                                   wraps=manager.stop_all) as called:
                window._actions["stop"].trigger()
            self.assertEqual(called.call_count, 1,
                             "the Stop toolbar action did not reach the manager")
            return

        menu_action, method_name = {
            "start_link": ("Start", "start_links"),
            "pause_link": ("Pause", "pause_links"),
            "stop_link": ("Stop", "stop_links"),
        }[action]
        item = self._row(window, uid)
        window.tree.clearSelection()
        item.setSelected(True)
        window.tree.setCurrentItem(item)
        window.tree.scrollToItem(item)
        position = window.tree.visualItemRect(item).center()

        def choose(menu: QMenu, *_args, **_kwargs) -> None:
            entries = [entry for entry in menu.actions()
                       if entry.text() == menu_action]
            self.assertEqual(len(entries), 1,
                             f"the row menu has no {menu_action!r} action")
            self.assertTrue(entries[0].isEnabled(),
                            f"the row menu's {menu_action!r} action is disabled")
            entries[0].trigger()

        method = getattr(manager, method_name)
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, position,
                                  window.tree.viewport().mapToGlobal(position))
        with (mock.patch.object(QMenu, "exec", choose),
              mock.patch.object(manager, method_name, wraps=method) as called):
            # Deliver a real context-menu event through the tree's policy; the
            # modal menu itself is stubbed only so the test cannot block.
            QApplication.sendEvent(window.tree.viewport(), event)
        self.assertEqual(called.call_count, 1,
                         f"the row menu's {menu_action!r} action did not reach the manager")
        self.assertEqual(called.call_args.args[0], [uid])

    def _run_case(self, instant: str, action: str, *, archive: bool,
                  collision: bool = False) -> None:
        payload = self.archive_payload if archive else _matrix.PAYLOAD
        name = "archive.zip" if archive else "matrix.bin"
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp,
              LocalServer(payload) as server):
            with self._window(tmp, Path(config_tmp) / "config",
                              archive=archive) as (window, manager):
                # Stop the manager's scheduling so the timer cannot start the link
                # before the collision file exists.
                manager.stop_all()
                package = manager.add_package("UiBoundary")
                link = manager.add_link(package, url=server.url("/" + name),
                                        name=name, size=len(payload))
                self.assertIsNotNone(link)
                dest = Path(tmp) / name
                link.path = str(dest)
                self.app.processEvents()
                if collision:
                    dest.write_bytes(b"X" * len(payload))
                    manager.start_all()
                    manager.tick()
                    self.assertEqual(link.state, State.UNVERIFIED)
                    manager.start_all()
                    gate_dest = Path(tmp) / "archive (1).zip"
                else:
                    manager.start_all()
                    gate_dest = dest

                with self.matrix._gate_instant(manager, instant, gate_dest) as (release, entered):
                    manager.tick()
                    self.assertTrue(entered.wait(20),
                                    f"{instant}: job never reached the gate")
                    self.matrix._assert_not_demoted(link, f"{instant} before action")
                    self._assert_row_not_demoted(window, link,
                                                 f"{instant} before action")

                    self._invoke(window, link.uid, action)
                    self.matrix._assert_not_demoted(link,
                                                    f"{instant}/{action} immediately")
                    _status, data = self._assert_row_not_demoted(
                        window, link, f"{instant}/{action} immediately")
                    if data.get("progress") is not None:
                        self.assertGreaterEqual(data["progress"], 0.0)
                        self.assertLessEqual(data["progress"], 1.0)
                    if release is not None:
                        release.set()

                    self.matrix._advance_to_finished(manager, link)
                    self.app.processEvents()
                    self.matrix._assert_outputs(tmp, link, archive=archive,
                                                delete=False, collision=collision)
                    self.assertEqual(link.state, State.FINISHED)
                    self._assert_finished_row(window, link)

                # The real Start action must not restart a finished link or
                # create another output file.
                files = self.matrix._files(tmp)
                served = server.served()
                window._actions["start"].trigger()
                for _ in range(5):
                    manager.tick()
                self.assertEqual(link.state, State.FINISHED)
                self.assertEqual(server.served(), served,
                                 "Start issued a new request for a finished link")
                self.assertEqual(self.matrix._files(tmp), files,
                                 "Start changed a finished link's output")
                self._assert_finished_row(window, link)

                # The row-menu Start path must also be wired and must not
                # revive a finished link.
                self._invoke(window, link.uid, "start_link")
                manager.tick()
                self.assertEqual(link.state, State.FINISHED)
                self.assertEqual(server.served(), served)
                self.assertEqual(self.matrix._files(tmp), files)
                self._assert_finished_row(window, link)

    def test_failed_extraction_is_rendered_as_an_error(self):
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp):
            with self._window(tmp, Path(config_tmp) / "config",
                              archive=False) as (window, manager):
                package = manager.add_package("BrokenSet")
                archive = Path(tmp) / "show.part1.rar"
                archive.write_bytes(b"volume")
                link = manager.add_link(package,
                                        url="https://example.invalid/show.part1.rar",
                                        name="show.part1.rar",
                                        size=archive.stat().st_size)
                link.path = str(archive)
                link.state = State.FINISHED
                link.downloaded = archive.stat().st_size
                window.tree.rebuild()
                self.app.processEvents()

                item = self._row(window, link.uid)
                window.tree.clearSelection()
                item.setSelected(True)
                self.app.processEvents()
                self.assertEqual(window.detail_status.value.text(), "Finished")

                # The extraction fails after the row was selected and shown.
                link.error = "extraction failed: Truncated RAR file data"
                link.comment = "extraction failed"
                manager.linkUpdated.emit(link.uid)
                self.app.processEvents()

                status, data = self._rendered(window, link.uid)
                self.assertEqual(status, "Extraction failed",
                                 "a failed extraction still renders as Finished")
                self.assertEqual(data.get("progress"), 1.0)
                self.assertEqual(data.get("color"), window._colors["negative"],
                                 "the progress bar kept the success colour")
                self.assertEqual(item.foreground(COL_STATUS).color().name(),
                                 window._colors["negative"])
                self.assertIn("Truncated RAR file data", item.toolTip(COL_STATUS))
                self.assertIn("Truncated RAR file data", item.toolTip(COL_FILE))
                package_item = window.tree._package_items[package.uid]
                self.assertEqual(package_item.text(COL_STATUS), "Extraction failed")

                # The selected row's details must not keep the stale Finished.
                self.assertTrue(window.detail_status.value.text().startswith(
                    "Extraction failed — "), window.detail_status.value.text())

    def test_real_three_volume_rar_download_waits_extracts_and_finishes(self):
        if not rar_tool_installed():
            self.skipTest("a RAR-capable tool is required for the live set")
        data = Path(__file__).with_name("data")
        names = [f"rar3-vols.part{part}.rar" for part in (1, 2, 3)]
        payloads = {f"/{name}": (data / name).read_bytes() for name in names}
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp,
              LocalServer(b"", payloads=payloads) as server):
            with self._window(tmp, Path(config_tmp) / "config",
                              archive=True) as (window, manager):
                manager.settings.extract_delete_archive = True
                manager.settings.chunks_per_file = 1
                # One volume at a time makes both waiting phases observable;
                # three fast loopback volumes could otherwise finish in one
                # tick and skip the "(2 parts not finished yet)" render.
                manager.settings.max_per_host = 1
                notes: list[tuple[str, str]] = []
                manager.notification.connect(
                    lambda title, message: notes.append((title, message)))
                package = manager.add_package("RealSet")
                links = [manager.add_link(package, url=server.url("/" + name),
                                          name=name, size=len(payloads["/" + name]))
                         for name in names]
                self.assertTrue(all(links), "a volume was rejected as a duplicate")
                window.tree.rebuild()
                self.app.processEvents()
                target = Path(tmp) / "RealSet" / "rar3-vols"
                extracting: list[tuple[str, str]] = []

                def note_extracting(uid: str) -> None:
                    if links[0].state != State.EXTRACTING or extracting:
                        return
                    # Refresh through the production update path, so the
                    # assertion does not depend on signal connection order.
                    window.tree.update_link(links[0].uid)
                    window.tree.update_package(package.uid)
                    link_item = window.tree._link_items.get(links[0].uid)
                    package_item = window.tree._package_items.get(package.uid)
                    if link_item is not None and package_item is not None:
                        extracting.append((link_item.text(COL_STATUS),
                                           package_item.text(COL_STATUS)))

                waits: list[tuple[str, str, str, bool, int]] = []

                def note_waiting(uid: str) -> None:
                    if (uid != links[0].uid
                            or "waiting for the other volumes" not in links[0].comment):
                        return
                    comment = links[0].comment
                    if waits and waits[-1][0] == comment:
                        return
                    window.tree.update_link(links[0].uid)
                    item = window.tree._link_items.get(links[0].uid)
                    if item is not None:
                        waits.append((comment, item.text(COL_COMMENT),
                                      item.text(COL_STATUS), target.exists(),
                                      len(notes)))

                manager.linkUpdated.connect(note_extracting)
                manager.linkUpdated.connect(note_waiting)
                manager.start_all()

                def pump(predicate, timeout: float, message: str) -> None:
                    deadline = time.time() + timeout
                    while time.time() < deadline:
                        manager.tick()
                        self.app.processEvents()
                        if predicate():
                            return
                        time.sleep(0.005)
                    self.fail(message)

                # Both waiting notes are captured from the real renders as they
                # happen, not from a timing window, so the assertions cannot
                # race the loopback server.
                pump(lambda: manager.pending_count() == 0
                     and all(link.meta.get("extracted") for link in links),
                     30, "the three-volume set was never downloaded and extracted")
                window.tree.rebuild()
                self.app.processEvents()

                self.assertEqual([link.state for link in links],
                                 [State.FINISHED] * 3)
                self.assertEqual([link.path for link in links], [str(target)] * 3)
                self.assertEqual(
                    hashlib.sha256(
                        (target / "vols" / "bigfile.txt").read_bytes()).hexdigest(),
                    "57613b4a0d18b31472c9abe90780dcaf834f4edf48e79008f027a99710cf3632")
                self.assertEqual(
                    (target / "vols" / "smallfile.txt").stat().st_size, 2050)
                self.assertFalse(list((Path(tmp) / "RealSet").glob("*.rar")),
                                 "the volumes were not deleted after extraction")
                self.assertEqual(notes,
                                 [("Downloads finished",
                                   "RealSet: all downloads are complete")])
                self.assertEqual(waits, [
                    ("waiting for the other volumes (2 parts not finished yet)",
                     "waiting for the other volumes (2 parts not finished yet)",
                     "Finished", False, 0),
                    ("waiting for the other volumes (1 part not finished yet)",
                     "waiting for the other volumes (1 part not finished yet)",
                     "Finished", False, 0),
                ], "the waiting phases were not rendered")

                for link in links:
                    item = self._row(window, link.uid)
                    self.assertEqual(item.text(COL_STATUS), "Finished")
                    self.assertEqual(
                        item.data(COL_PROGRESS, PROGRESS_ROLE)["progress"], 1.0)
                self.assertEqual(self._row(window, links[0].uid).text(COL_COMMENT),
                                 "extracted")
                for link in links[1:]:
                    item = self._row(window, link.uid)
                    self.assertEqual(item.text(COL_COMMENT), "")
                    self.assertEqual(item.toolTip(COL_COMMENT), str(target),
                                     "a deleted volume did not follow the payload")
                self.assertEqual(
                    window.tree._package_items[package.uid].text(COL_STATUS),
                    "Finished")
                self.assertEqual(extracting, [("Extracting", "Extracting")],
                                 "the extraction phase was not rendered as such")

    def test_live_corrupt_rar_notifies_once_and_keeps_the_archive(self):
        payload = b"this is not a rar archive"
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp,
              LocalServer(b"", payloads={"/broken.rar": payload}) as server):
            with self._window(tmp, Path(config_tmp) / "config",
                              archive=True) as (window, manager):
                manager.settings.extract_delete_archive = True
                notes: list[tuple[str, str]] = []
                manager.notification.connect(
                    lambda title, message: notes.append((title, message)))
                package = manager.add_package("Broken")
                link = manager.add_link(package, url=server.url("/broken.rar"),
                                        name="broken.rar", size=len(payload))
                self.assertTrue(link)
                window.tree.rebuild()
                manager.start_all()

                deadline = time.time() + 20
                while time.time() < deadline and not link.extraction_failed:
                    manager.tick()
                    self.app.processEvents()
                    time.sleep(0.005)
                self.assertTrue(link.extraction_failed,
                                "the corrupt archive was never reported as failed")
                self.assertTrue(link.extraction_error)
                window.tree.rebuild()
                self.app.processEvents()

                self.assertEqual([title for title, _message in notes],
                                 ["Extraction failed"],
                                 "a failed extraction must notify exactly once")
                self.assertIn("broken.rar", notes[0][1])
                self.assertIn(link.extraction_error, notes[0][1])

                item = self._row(window, link.uid)
                self.assertEqual(item.text(COL_STATUS), "Extraction failed")
                self.assertEqual(
                    item.data(COL_PROGRESS, PROGRESS_ROLE)["progress"], 1.0)
                self.assertEqual(item.foreground(COL_STATUS).color().name(),
                                 window._colors["negative"])
                self.assertIn(link.extraction_error, item.toolTip(COL_STATUS))
                self.assertEqual(
                    window.tree._package_items[package.uid].text(COL_STATUS),
                    "Extraction failed")

                self.assertTrue(Path(link.path).exists(),
                                "a failed extraction must keep the archive")
                target = Path(tmp) / "Broken" / "broken"
                leftovers = ([path for path in target.rglob("*") if path.is_file()]
                             if target.exists() else [])
                self.assertFalse(leftovers,
                                 "a failed extraction left payload files")

    def test_connection_counts_are_visible_while_downloading(self):
        payload = bytes(range(256)) * 8192  # 2 MiB = two 1 MiB segments
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp,
              LocalServer(payload, chunk_delay=0.04) as server):
            with self._window(tmp, Path(config_tmp) / "config",
                              archive=False) as (window, manager):
                manager.stop_all()
                package = manager.add_package("ConnectionCount")
                link = manager.add_link(package, url=server.url("/slow.bin"),
                                        name="slow.bin", size=len(payload),
                                        skip_duplicates=False)
                self.assertIsNotNone(link)
                self.assertEqual(
                    window.tree.headerItem().text(COL_CONNECTIONS), "Connections")
                window.tree.rebuild()

                window._actions["start"].trigger()
                deadline = time.time() + 15
                while time.time() < deadline and not (
                        link.state == State.ACTIVE and link.connections == 2):
                    manager.tick()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertEqual(link.state, State.ACTIVE)
                self.assertEqual(link.connections, 2,
                                 "two range workers should be active")
                self.app.processEvents()

                row = self._row(window, link.uid)
                self.assertEqual(row.text(COL_CONNECTIONS), "2")
                self.assertEqual(row.data(COL_CONNECTIONS, SORT_ROLE), 2)
                self.assertIn("2 active connections",
                              row.toolTip(COL_CONNECTIONS))
                self.assertEqual(row.text(COL_STATUS), "Downloading",
                                 "the connection count belongs in its own column")
                package_row = window.tree._package_items[package.uid]
                self.assertEqual(package_row.text(COL_CONNECTIONS), "2")
                self.assertEqual(package_row.data(COL_CONNECTIONS, SORT_ROLE), 2)

                window.tree.clearSelection()
                row.setSelected(True)
                self.app.processEvents()
                self.assertEqual(window.detail_connections.caption.text(),
                                 "Connections")
                self.assertEqual(window.detail_connections.value.text(), "2")

                deadline = time.time() + 5
                while (time.time() < deadline
                       and "2 connections" not in window.status_main.text()):
                    manager.tick()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertIn("2 connections", window.status_main.text())

                deadline = time.time() + 15
                while time.time() < deadline and link.state != State.FINISHED:
                    manager.tick()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertEqual(link.state, State.FINISHED)
                manager.tick()
                self.app.processEvents()
                self.assertEqual(row.text(COL_CONNECTIONS), "")
                self.assertEqual(package_row.text(COL_CONNECTIONS), "")
                self.assertEqual(window.detail_connections.value.text(), "—")

                # A selected package row must refresh the details strip when
                # a child link's connection count changes.
                extra = manager.add_package("Selected package")
                first = manager.add_link(extra, url="https://example.invalid/a.bin",
                                         name="a.bin", size=1000,
                                         skip_duplicates=False)
                second = manager.add_link(extra, url="https://example.invalid/b.bin",
                                          name="b.bin", size=1000,
                                          skip_duplicates=False)
                first.state = State.ACTIVE
                first.connections = 2
                second.state = State.ACTIVE
                second.connections = 1
                window.tree.rebuild()
                package_item = window.tree._package_items[extra.uid]
                window.tree.clearSelection()
                package_item.setSelected(True)
                self.app.processEvents()
                self.assertEqual(window.detail_connections.value.text(), "3")
                first.connections = 4
                manager.linkUpdated.emit(first.uid)
                self.app.processEvents()
                self.assertEqual(package_item.text(COL_CONNECTIONS), "5")
                self.assertEqual(window.detail_connections.value.text(), "5",
                                 "package selection details ignored the child update")

                window._on_stats({"speed": 1024.0, "active": 1, "waiting": 0,
                                  "remaining": 0, "connections": 1,
                                  "running": True})
                self.assertIn("1 connection", window.status_main.text())
                self.assertNotIn("1 connections", window.status_main.text())

    def _assert_toolbar_selectors(self, window):
        """Check the three download selectors sit between Stats and Clipboard."""
        toolbar = window.toolbar
        pairs = [(action, toolbar.widgetForAction(action))
                 for action in toolbar.actions()]
        pairs = [(action, widget) for action, widget in pairs
                 if widget is not None]
        order = [widget for _action, widget in pairs]
        stats_button = toolbar.widgetForAction(window.actions["stats"])
        stats_index = order.index(stats_button)
        clipboard_index = order.index(window.clipboard_button)
        selectors = (window.concurrent_box, window.speed_box, window.threads_box)
        containers = [selector.parentWidget() for selector in selectors]
        indexes = []
        for selector, container in zip(selectors, containers):
            self.assertEqual(container.objectName(), "toolbar-selector")
            self.assertIs(container.parentWidget(), toolbar)
            layout = container.layout()
            self.assertIsInstance(layout.itemAt(0).widget(), QLabel,
                                  "a selector has no icon label before it")
            self.assertIs(layout.itemAt(1).widget(), selector)
            indexes.append(order.index(container))
        self.assertEqual(indexes, sorted(indexes),
                         "the selectors are out of order")
        for index in indexes:
            self.assertGreater(index, stats_index,
                               "a selector is not between Statistics and Clipboard")
            self.assertLess(index, clipboard_index,
                            "a selector is not between Statistics and Clipboard")
        # Small gaps follow Statistics and separate the selectors.
        for index in (stats_index, indexes[0], indexes[1]):
            gap = order[index + 1]
            self.assertEqual(gap.objectName(), "toolbar-gap")
            self.assertEqual(gap.width(), MainWindow.TOOLBAR_GAP,
                             "the toolbar gap is not visible")
        # A separator and Clipboard follow the threads selector, then Log.
        self.assertTrue(pairs[indexes[2] + 1][0].isSeparator(),
                        "no separator between the selectors and Clipboard")
        self.assertIs(pairs[indexes[2] + 2][1], window.clipboard_button)
        log_button = order[indexes[2] + 3]
        self.assertIsInstance(log_button, QToolButton)
        self.assertIs(log_button.defaultAction(), window.actions["log"])
        self.assertEqual(indexes[2] + 3, len(order) - 1,
                         "Log is not the last toolbar item")
        return order

    def _wait_visible(self, widget, timeout=2.0):
        """Process events until *widget* shows or *timeout* seconds pass."""
        deadline = time.monotonic() + timeout
        while not widget.isVisible() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        return widget.isVisible()

    def _open_overflow_selectors(self, window):
        """Open the toolbar overflow and return its extension button."""
        extension = window.toolbar.findChild(QToolButton,
                                             "qt_toolbar_ext_button")
        self.assertIsNotNone(extension,
                             "the toolbar has no overflow extension button")
        self.assertTrue(extension.isVisible(),
                        "the overflow extension button is hidden at 920 px")
        selectors = (window.concurrent_box, window.speed_box, window.threads_box)
        self.assertTrue(any(box.isVisible() for box in selectors),
                        "no selector is visible at 920 px")
        self.assertFalse(extension.isChecked())
        extension.click()
        for box in selectors:
            self.assertTrue(
                self._wait_visible(box),
                "a selector is not reachable from the toolbar overflow "
                "extension button")
        self.assertEqual(window.width(), 920,
                         "expanding the toolbar changed the window width")
        return extension

    def test_simultaneous_downloads_selector_updates_the_limit(self):
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp):
            config = Path(config_tmp) / "config"
            with self._window(tmp, config, archive=False) as (window, manager):
                box = window.concurrent_box
                self.assertTrue(box.isVisible(),
                                "the simultaneous downloads selector is hidden")
                self.assertTrue(window.speed_box.isVisible())
                # The selectors sit between Statistics and Clipboard, with only
                # a gap between the concurrent and speed selectors.
                order = self._assert_toolbar_selectors(window)
                self.assertIs(window.speed_box.parentWidget().parentWidget(),
                              window.toolbar)
                speed_index = order.index(window.speed_box.parentWidget())
                self.assertEqual(order.index(box.parentWidget()), speed_index - 2,
                                 "the selector is not next to the speed selector")
                self.assertEqual(order[speed_index - 1].objectName(),
                                 "toolbar-gap")

                self.assertEqual(box.minimum(), 1)
                self.assertEqual(box.maximum(), 16)
                self.assertEqual(box.value(), 1,
                                 "the selector ignored settings.max_concurrent")
                self.assertEqual(box.accessibleName(), "Simultaneous downloads")
                self.assertIn("Simultaneous downloads", box.toolTip())
                self.assertEqual(box.suffix(), " at once")
                self.assertGreaterEqual(
                    box.lineEdit().width(),
                    box.lineEdit().fontMetrics().horizontalAdvance("16 at once"),
                    "the widest selector text is clipped")

                with mock.patch("jdlite.config.config_dir", return_value=config):
                    box.setValue(4)
                self.assertEqual(window.settings.max_concurrent, 4)
                self.assertEqual(manager.settings.max_concurrent, 4)
                saved = json.loads((config / "settings.json").read_text(
                    encoding="utf-8"))
                self.assertEqual(saved["max_concurrent"], 4,
                                 "the selector did not persist the new limit")

                # Applying settings updates the visible selector.
                window.settings.max_concurrent = 2
                window._apply_settings_to_ui()
                self.assertEqual(box.value(), 2,
                                 "the selector stayed stale after Settings changed")
                # An external settings change is picked up on the next tick.
                window.settings.max_concurrent = 5
                window._periodic()
                self.assertEqual(box.value(), 5,
                                 "the selector stayed stale after settings changed")

    def test_threads_per_download_selector_updates_chunks(self):
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp):
            config = Path(config_tmp) / "config"
            with self._window(tmp, config, archive=False) as (window, manager):
                box = window.threads_box
                self.assertTrue(box.isVisible(),
                                "the threads per download selector is hidden")
                order = self._assert_toolbar_selectors(window)
                container = box.parentWidget()
                self.assertIs(container.parentWidget(), window.toolbar)
                speed_index = order.index(window.speed_box.parentWidget())
                self.assertEqual(order.index(container), speed_index + 2,
                                 "the selector is not next to the speed selector")
                self.assertEqual(order[speed_index + 1].objectName(),
                                 "toolbar-gap")
                self.assertEqual(box.minimum(), 1)
                self.assertEqual(box.maximum(), 99)
                self.assertEqual(box.value(), 2,
                                 "the selector ignored settings.chunks_per_file")
                self.assertEqual(box.accessibleName(), "Threads per download")
                self.assertIn("Threads per download", box.toolTip())
                self.assertEqual(box.suffix(), " threads")
                self.assertGreaterEqual(
                    box.lineEdit().width(),
                    box.lineEdit().fontMetrics().horizontalAdvance("99 threads"),
                    "the widest selector text is clipped")
                self.assertEqual(
                    Settings.from_dict({"chunks_per_file": 500}).chunks_per_file, 99)

                with mock.patch("jdlite.config.config_dir", return_value=config):
                    box.setValue(99)
                self.assertEqual(window.settings.chunks_per_file, 99)
                self.assertEqual(manager.settings.chunks_per_file, 99)
                saved = json.loads((config / "settings.json").read_text(
                    encoding="utf-8"))
                self.assertEqual(saved["chunks_per_file"], 99,
                                 "the selector did not persist the thread count")

                window.settings.chunks_per_file = 32
                window._apply_settings_to_ui()
                self.assertEqual(box.value(), 32,
                                 "the selector stayed stale after Settings changed")
                window.settings.chunks_per_file = 48
                window._periodic()
                self.assertEqual(box.value(), 48,
                                 "the selector stayed stale after settings changed")

    def test_toolbar_selectors_stay_reachable_at_minimum_width(self):
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp):
            config = Path(config_tmp) / "config"
            with self._window(tmp, config, archive=False) as (window, manager):
                self.assertEqual(window.minimumSize().width(), 920)
                self.assertEqual(window.minimumSize().height(), 540)
                self._assert_toolbar_selectors(window)
                window.resize(920, 700)
                self.app.processEvents()
                self.assertEqual(window.width(), 920,
                                 "the window did not shrink to 920 px")
                self.assertEqual(window.height(), 700)
                # A saved 920x700 geometry must restore at the same size and
                # still reach the overflowed selectors the same way.
                window._save_ui()
                extension = self._open_overflow_selectors(window)
                with mock.patch("jdlite.config.config_dir", return_value=config):
                    window.threads_box.setValue(7)
                self.assertEqual(window.settings.chunks_per_file, 7)
                self.assertEqual(manager.settings.chunks_per_file, 7)
                extension.click()
                self.app.processEvents()

            with self._window(tmp, config, archive=False) as (window, _manager):
                self.assertEqual(window.width(), 920,
                                 "restoring 920x700 forced a wider window")
                self.assertEqual(window.height(), 700)
                self._assert_toolbar_selectors(window)
                self._open_overflow_selectors(window)

    def test_auto_retry_button_toggles_and_queues_failed_downloads(self):
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp):
            config = Path(config_tmp) / "config"
            with self._window(tmp, config, archive=False) as (window, manager):
                button = window.auto_retry_button
                self.assertTrue(button.isVisible())
                self.assertTrue(button.isCheckable())
                self.assertFalse(button.isChecked())
                self.assertIn("retry", button.toolTip().lower())
                self.assertIn("failed", button.text().lower())
                package = manager.add_package("Retry")
                link = manager.add_link(
                    package, url="https://example.test/problem.bin",
                    name="problem.bin", skip_duplicates=False)
                link.state = State.FAILED
                link.error = "HTTP 403"

                with mock.patch("jdlite.config.config_dir", return_value=config):
                    button.click()
                self.assertTrue(button.isChecked())
                self.assertTrue(window.settings.auto_retry_failed)
                self.assertTrue(manager.settings.auto_retry_failed)
                self.assertEqual(link.state, State.QUEUED,
                                 "the button did not queue a failed download")
                self.assertEqual(link.error, "")
                self.assertNotIn("attempts", link.meta)
                saved = json.loads((config / "settings.json").read_text(
                    encoding="utf-8"))
                self.assertTrue(saved["auto_retry_failed"],
                                "the button did not persist the setting")

                with mock.patch("jdlite.config.config_dir", return_value=config):
                    button.click()
                self.assertFalse(button.isChecked())
                self.assertFalse(window.settings.auto_retry_failed)
                saved = json.loads((config / "settings.json").read_text(
                    encoding="utf-8"))
                self.assertFalse(saved["auto_retry_failed"])

                # Turning the button off cancels a retry that is waiting.
                window.settings.auto_retry_failed = True
                manager.settings.auto_retry_failed = True
                link.state = State.ACTIVE
                link.meta.pop("attempts", None)
                manager._on_failed(package, link, "HTTP 503")
                self.assertEqual(link.state, State.QUEUED)
                self.assertTrue(link.meta.get("auto_retry"))
                window._periodic()
                self.assertTrue(button.isChecked())
                with mock.patch("jdlite.config.config_dir", return_value=config):
                    button.click()
                self.assertFalse(button.isChecked())
                self.assertEqual(link.state, State.FAILED)
                self.assertNotIn("next_try", link.meta)
                self.assertNotIn("auto_retry", link.meta)

                # External settings changes update the button on the next tick.
                window.settings.auto_retry_failed = True
                window._periodic()
                self.assertTrue(button.isChecked())
                window.settings.auto_retry_failed = False
                window._periodic()
                self.assertFalse(button.isChecked())

    def test_old_saved_column_layout_keeps_connections_visible(self):
        """A pre-Connections 9-column header must not map onto the new columns."""
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp):
            config = Path(config_tmp) / "config"
            config.mkdir(parents=True, exist_ok=True)

            # Build a real saved header from the old 9-column Downloads tree,
            # with ETA (old index 5) hidden.  Restoring it by index would hide
            # the new Connections column that now occupies index 5.
            old_tree = QTreeWidget()
            old_tree.setColumnCount(9)
            old_tree.setHeaderLabels([
                "File", "Host", "Size", "Progress", "Speed",
                "ETA", "Status", "Added", "Comment",
            ])
            old_header = old_tree.header()
            old_header.setSectionsMovable(True)
            old_header.setStretchLastSection(True)
            old_header.resizeSection(5, 68)
            old_header.setSectionHidden(5, True)
            old_state = bytes(old_header.saveState().toBase64()).decode()
            old_tree.deleteLater()
            self.app.processEvents()
            write_json(config / UI_FILE, {
                "header": old_state,
                "tab": 1,
                "log_visible": False,
                "filter": "keep me",
            })

            with self._window(tmp, config, archive=False) as (window, _manager):
                # Only the header layout is version-gated; unrelated window
                # state from the old file must still restore.
                self.assertEqual(window.tabs.currentIndex(), 1)
                self.assertEqual(window.filter.text(), "keep me")
                self.assertFalse(window.actions["log"].isChecked())
                self.assertTrue(window.log_dock.isHidden())
                window.tabs.setCurrentIndex(0)
                self.app.processEvents()

                header = window.tree.header()
                self.assertEqual(window.tree.columnCount(), len(HEADERS))
                self.assertFalse(header.isSectionHidden(COL_CONNECTIONS),
                                 "the old hidden ETA position hid Connections")
                self.assertGreater(header.sectionSize(COL_CONNECTIONS), 0)
                self.assertEqual(header.sectionSize(COL_CONNECTIONS),
                                 COLUMN_WIDTHS[COL_CONNECTIONS])
                self.assertFalse(header.isSectionHidden(COL_ETA),
                                 "the old layout must reset when its version differs")
                self.assertEqual(header.sectionSize(COL_ETA),
                                 COLUMN_WIDTHS[COL_ETA])

                # A current-version layout saves its version and still restores
                # its own hidden columns and widths.
                header.setSectionHidden(COL_HOST, True)
                header.resizeSection(COL_FILE, 412)
                window._save_ui()
                saved = json.loads((config / UI_FILE).read_text(encoding="utf-8"))
                self.assertEqual(saved.get("column_layout_version"),
                                 COLUMN_LAYOUT_VERSION)
                self.assertTrue(saved.get("header"))

            with self._window(tmp, config, archive=False) as (window, _manager):
                header = window.tree.header()
                self.assertTrue(header.isSectionHidden(COL_HOST),
                                "the current-version column layout was not restored")
                self.assertEqual(header.sectionSize(COL_FILE), 412)
                self.assertFalse(header.isSectionHidden(COL_CONNECTIONS))

    def test_settings_offers_opt_in_ytdlp_page_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            dialog = SettingsDialog(Settings(download_dir=tmp), {})
            try:
                self.assertFalse(dialog.ytdlp_probe.isChecked())
                dialog.ytdlp_probe.setChecked(True)
                dialog.accept()
                self.assertTrue(dialog.updated.ytdlp_probe)
                self.assertTrue(Settings.from_dict({"ytdlp_probe": True}).ytdlp_probe)
            finally:
                dialog.deleteLater()
                self.app.processEvents()

    def test_settings_offers_full_ytdlp_extractor_matching(self):
        with tempfile.TemporaryDirectory() as tmp:
            dialog = SettingsDialog(Settings(download_dir=tmp), {})
            try:
                self.assertTrue(dialog.use_ytdlp_extractors.isChecked())
                self.assertTrue(Settings().use_ytdlp_extractors)
                dialog.use_ytdlp_extractors.setChecked(False)
                dialog.accept()
                self.assertFalse(dialog.updated.use_ytdlp_extractors)
                self.assertFalse(
                    Settings.from_dict({"use_ytdlp_extractors": False})
                    .use_ytdlp_extractors)
            finally:
                dialog.deleteLater()
                self.app.processEvents()

    def test_real_ui_actions_at_completion_boundaries(self):
        # The two transfer gates plus every post-publish gate, for both the
        # plain and auto-extract paths and all four user actions.
        instants = ("after_bytes", "before_finalise", "after_publish",
                    "before_done_queue", "done_queued")
        actions = ("pause_link", "stop_link", "pause_all", "stop_all")
        for instant in instants:
            for action in actions:
                for archive in (False, True):
                    with self.subTest(instant=instant, action=action,
                                      archive=archive):
                        self._run_case(instant, action, archive=archive)

        # The same stale-destination path through the UI for an archive: the
        # stale archive survives, verification publishes a unique archive, and
        # extraction produces exactly one output directory.
        with self.subTest(instant="before_finalise", action="pause_link",
                          archive=True, stale=True):
            self._run_case("before_finalise", "pause_link", archive=True,
                           collision=True)

    def test_verification_progress_is_rendered_below_100_percent(self):
        """A queued/running/paused verification must not reuse stale bytes."""
        payload = bytes(range(256)) * 4096 + b"ui-verification"
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp,
              LocalServer(payload, chunk_delay=0.08) as server):
            with self._window(tmp, Path(config_tmp) / "config",
                              archive=False) as (window, manager):
                # Start from a stopped queue: this test is about the explicit
                # Start action, not the queue's 250 ms scheduler racing it.
                manager.stop_all()
                package = manager.add_package("UiVerification")
                link = manager.add_link(package, url=server.url("/slow.bin"),
                                        name="stale.bin", size=len(payload))
                self.assertIsNotNone(link)
                dest = Path(tmp) / "stale.bin"
                dest.write_bytes(b"W" * len(payload))
                link.path = str(dest)
                self.app.processEvents()

                # First Start only marks the same-size file unverified.
                window._actions["start"].trigger()
                manager.tick()
                self.assertEqual(link.state, State.UNVERIFIED)
                status, data = self._rendered(window, link.uid)
                self.assertIn("unverified", status.lower())
                self.assertIsNone(data.get("progress"),
                                  "an unverified stale destination rendered progress")
                self.assertEqual(data.get("text"), "",
                                 "an unverified stale destination rendered 100% text")
                package_item = window.tree._package_items[package.uid]
                package_data = package_item.data(COL_PROGRESS, PROGRESS_ROLE)
                self.assertIsNone(package_data.get("progress"),
                                  "the package row rendered progress from a stale file")
                self.assertEqual(package_data.get("text"), "")

                # The details strip must not present the stale file as the
                # completed download either.
                item = self._row(window, link.uid)
                window.tree.clearSelection()
                item.setSelected(True)
                self.app.processEvents()
                self.assertTrue(window.detail_size.value.text().startswith("0 B /"),
                                "details rendered stale bytes as completed: "
                                f"{window.detail_size.value.text()!r}")

                # Second Start queues a real verification download from zero.
                window._actions["start"].trigger()
                self.assertEqual(link.state, State.QUEUED)
                status, data = self._rendered(window, link.uid)
                self.assertIn("queued", status.lower())
                self._assert_progress_text(window, link, "queued verification")
                self.assertLess(data["progress"], 1.0,
                                "queued verification rendered stale 100% progress")

                manager.tick()
                deadline = time.time() + 10
                while time.time() < deadline and link.state == State.QUEUED:
                    manager.tick()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertEqual(link.state, State.ACTIVE)
                status, data = self._rendered(window, link.uid)
                self.assertIn("downloading", status.lower())
                self._assert_progress_text(window, link, "running verification")
                self.assertLess(data["progress"], 1.0,
                                "running verification rendered stale 100% progress")

                window._actions["pause"].trigger()
                self.assertEqual(link.state, State.PAUSED)
                status, data = self._rendered(window, link.uid)
                self.assertIn("paused", status.lower())
                self._assert_progress_text(window, link, "paused verification")
                self.assertLess(data["progress"], 1.0,
                                "paused verification rendered stale 100% progress")

                # Resuming verification must publish the verified bytes to a
                # unique output, leave the stale same-size file untouched, and
                # then render the completed row as 100% Finished.
                window._actions["start"].trigger()
                self.assertEqual(link.state, State.QUEUED)
                deadline = time.time() + 10
                while (time.time() < deadline and link.state == State.QUEUED):
                    manager.tick()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertIn(link.state, (State.ACTIVE, State.FINISHED))
                if link.state == State.ACTIVE:
                    self.matrix._advance_to_finished(manager, link)
                else:
                    manager.tick()
                self.app.processEvents()
                self.assertEqual(link.state, State.FINISHED)
                unique = Path(link.path)
                self.assertEqual(unique.name, "stale (1).bin")
                self.assertEqual(unique.read_bytes(), payload)
                self.assertEqual(dest.read_bytes(), b"W" * len(payload),
                                 "the stale same-size file was overwritten")
                self.assertFalse(Path(str(unique) + ".part").exists())
                self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()
                                        if path.is_file()),
                                 ["stale (1).bin", "stale.bin"])
                self._assert_finished_row(window, link)

    def test_mixed_package_progress_ignores_unverified_bytes(self):
        """An unverified member must not hide or inflate measured progress."""
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp):
            with self._window(tmp, Path(config_tmp) / "config",
                              archive=False) as (window, manager):
                package = manager.add_package("Mixed")
                stale = manager.add_link(package, url="https://example.invalid/stale.bin",
                                         name="stale.bin", size=1000)
                active = manager.add_link(package, url="https://example.invalid/active.bin",
                                          name="active.bin", size=1000)
                self.assertIsNotNone(stale)
                self.assertIsNotNone(active)
                stale.state = State.UNVERIFIED
                stale.downloaded = 1000
                active.state = State.ACTIVE
                active.downloaded = 500
                window.tree.update_link(stale.uid)
                window.tree.update_link(active.uid)
                self.app.processEvents()

                status, link_data = self._rendered(window, stale.uid)
                self.assertIn("unverified", status.lower())
                self.assertIsNone(link_data.get("progress"))
                _status, active_data = self._rendered(window, active.uid)
                self.assertEqual(active_data.get("progress"), 0.5)

                package_item = window.tree._package_items[package.uid]
                data = package_item.data(COL_PROGRESS, PROGRESS_ROLE)
                self.assertEqual(data.get("progress"), 0.5,
                                 "the package bar did not ignore only the stale file")
                self.assertEqual(data.get("text"), "50%")

                # A finished member plus the unverified one must not make the
                # package claim completion.
                active.state = State.FINISHED
                active.downloaded = 1000
                window.tree.update_link(active.uid)
                data = package_item.data(COL_PROGRESS, PROGRESS_ROLE)
                self.assertIsNone(data.get("progress"),
                                  "a package with an unverified member rendered 100%")
                self.assertEqual(data.get("text"), "")

                # A separate package: one finished file plus a running
                # transfer of unknown size must stay indeterminate, not 100%.
                unknown_package = manager.add_package("UnknownSize")
                finished = manager.add_link(
                    unknown_package, url="https://example.invalid/done.bin",
                    name="done.bin", size=1000)
                running = manager.add_link(
                    unknown_package, url="https://example.invalid/running.mp4",
                    name="running.mp4", size=None)
                self.assertIsNotNone(finished)
                self.assertIsNotNone(running)
                finished.state = State.FINISHED
                finished.downloaded = 1000
                running.state = State.ACTIVE
                running.downloaded = 50
                window.tree.rebuild()
                unknown_item = window.tree._package_items[unknown_package.uid]
                data = unknown_item.data(COL_PROGRESS, PROGRESS_ROLE)
                self.assertIsNone(data.get("progress"),
                                  "an unknown-size active member left a finite total")
                self.assertEqual(data.get("text"), "")
                self.assertTrue(data.get("indeterminate"),
                                "an unknown-size package should render indeterminate")


if __name__ == "__main__":
    unittest.main()