"""FolderWatch: stable files, URL filtering, and processed/error moves."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest import mock

# Isolate every XDG path before the application modules resolve them.
_TMP = Path(tempfile.mkdtemp(prefix="jdlite-folderwatch-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.grabber import GrabLink, GrabPackage, LinkGrabber  # noqa: E402
from jdlite.folderwatch import (  # noqa: E402
    FOLDER_WATCH_EXTENSIONS,
    FolderWatch,
    fresh_urls,
    read_container,
)
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.scheduler import Scheduler, ScheduleStore  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.mainwindow import MainWindow  # noqa: E402
from jdlite.ui.settings_dialog import SettingsDialog  # noqa: E402
from server import LocalServer  # noqa: E402


class ManualClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FastFolderWatch(FolderWatch):
    """A test watcher that becomes ready on the next manual scan."""

    def __init__(self, **kwargs) -> None:
        kwargs["stable_seconds"] = 0.0
        kwargs["scan_interval_ms"] = 100000
        super().__init__(**kwargs)


class FolderWatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _watch(self, folder: Path, *, known: set[str] | None = None,
               stable: float = 0.0, clock: ManualClock | None = None):
        submitted: list[list[str]] = []
        messages: list[tuple[str, str]] = []

        def submit(urls: list[str], delivered) -> None:
            submitted.append(urls)
            delivered()

        watch = FolderWatch(
            known_urls=lambda: set(known or set()),
            submit=submit,
            logger=lambda level, message: messages.append((level, message)),
            stable_seconds=stable,
            clock=clock or ManualClock(),
            scan_interval_ms=100000,
        )
        error = watch.set_folder(str(folder))
        if error:
            raise AssertionError(error)
        return watch, submitted, messages

    def test_only_supported_extensions_are_processed(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            for suffix in FOLDER_WATCH_EXTENSIONS:
                (folder / f"links{suffix}").write_text(
                    f"https://example.com{suffix}\n", encoding="utf-8")
            (folder / "skip.zip").write_text(
                "https://example.com/skip\n", encoding="utf-8")
            watch, submitted, _messages = self._watch(folder)
            try:
                watch.scan()
                self.assertEqual(len(submitted), len(FOLDER_WATCH_EXTENSIONS))
                self.assertTrue((folder / "processed").is_dir())
                for suffix in FOLDER_WATCH_EXTENSIONS:
                    self.assertFalse((folder / f"links{suffix}").exists())
                self.assertTrue((folder / "skip.zip").is_file())
            finally:
                watch.stop()
                watch.deleteLater()

    def test_file_must_stop_changing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            source = folder / "links.txt"
            source.write_text("https://example.com/one\n", encoding="utf-8")
            os.utime(source, ns=(1_000_000_000, 1_000_000_000))
            clock = ManualClock()
            watch, submitted, _messages = self._watch(folder, stable=5, clock=clock)
            try:
                clock.advance(4)
                watch.scan()
                self.assertEqual(submitted, [])
                source.write_text("https://example.com/two\n", encoding="utf-8")
                os.utime(source, ns=(2_000_000_000, 2_000_000_000))
                watch.scan()
                clock.advance(4)
                watch.scan()
                self.assertEqual(submitted, [])
                clock.advance(1)
                watch.scan()
                self.assertEqual(submitted, [["https://example.com/two"]])
                self.assertTrue((folder / "processed" / "links.txt").is_file())
            finally:
                watch.stop()
                watch.deleteLater()

    def test_changed_queued_file_is_kept_and_reprocessed(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            source = folder / "links.txt"
            source.write_text("https://example.com/old\n", encoding="utf-8")
            os.utime(source, ns=(1_000_000_000, 1_000_000_000))
            submitted: list[list[str]] = []
            deliveries = []
            messages: list[tuple[str, str]] = []

            def submit(urls: list[str], delivered) -> None:
                submitted.append(urls)
                deliveries.append(delivered)

            watch = FolderWatch(
                submit=submit,
                logger=lambda level, message: messages.append((level, message)),
                stable_seconds=0,
                clock=ManualClock(),
                scan_interval_ms=100000,
            )
            error = watch.set_folder(str(folder))
            self.assertEqual(error, "")
            try:
                watch.scan()
                self.assertEqual(submitted, [["https://example.com/old"]])
                self.assertTrue(source.is_file())

                source.write_text("https://example.com/new\n", encoding="utf-8")
                os.utime(source, ns=(2_000_000_000, 2_000_000_000))
                deliveries[0]()
                deliveries[0]()

                self.assertTrue(source.is_file())
                self.assertFalse((folder / "processed" / "links.txt").exists())
                self.assertIn("changed while queued", messages[-1][1])

                watch.scan()
                watch.scan()
                self.assertEqual(submitted, [
                    ["https://example.com/old"],
                    ["https://example.com/new"],
                ])
                self.assertTrue(source.is_file())

                deliveries[1]()
                self.assertFalse(source.exists())
                processed = folder / "processed" / "links.txt"
                self.assertTrue(processed.is_file())
                self.assertIn("https://example.com/new",
                              processed.read_text(encoding="utf-8"))
            finally:
                watch.stop()
                watch.deleteLater()

    def test_duplicate_urls_are_filtered(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            source = folder / "links.txt"
            source.write_text(
                "https://example.com/old\nhttps://example.com/new\n",
                encoding="utf-8")
            clock = ManualClock()
            watch, submitted, _messages = self._watch(
                folder, known={"https://example.com/old"}, clock=clock)
            try:
                watch.scan()
                self.assertEqual(submitted, [["https://example.com/new"]])
                self.assertTrue((folder / "processed" / "links.txt").is_file())
            finally:
                watch.stop()
                watch.deleteLater()

    def test_all_duplicates_are_processed_without_submitting(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            source = folder / "links.txt"
            source.write_text("https://example.com/same\n", encoding="utf-8")
            clock = ManualClock()
            watch, submitted, messages = self._watch(
                folder, known={"https://example.com/same"}, clock=clock)
            try:
                watch.scan()
                self.assertEqual(submitted, [])
                self.assertTrue((folder / "processed" / "links.txt").is_file())
                self.assertEqual(messages[-1][0], "info")
            finally:
                watch.stop()
                watch.deleteLater()

    def test_empty_and_unreadable_files_go_to_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            empty = folder / "empty.txt"
            empty.write_text("no links here\n", encoding="utf-8")
            clock = ManualClock()
            watch, submitted, messages = self._watch(folder, clock=clock)
            try:
                watch.scan()
                self.assertEqual(submitted, [])
                self.assertTrue((folder / "error" / "empty.txt").is_file())
                self.assertEqual(messages[-1][0], "warning")
            finally:
                watch.stop()
                watch.deleteLater()

    def test_processed_name_collision_is_unique(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            (folder / "processed").mkdir()
            (folder / "processed" / "links.txt").write_text("old", encoding="utf-8")
            source = folder / "links.txt"
            source.write_text("https://example.com/file\n", encoding="utf-8")
            watch, _submitted, _messages = self._watch(folder)
            try:
                watch.scan()
                self.assertTrue((folder / "processed" / "links (1).txt").is_file())
            finally:
                watch.stop()
                watch.deleteLater()

    def test_missing_folder_is_rejected(self):
        watch = FolderWatch()
        try:
            error = watch.set_folder(str(Path(tempfile.gettempdir()) / "missing-jdlite-watch"))
            self.assertIn("not a directory", error)
            self.assertEqual(watch.folder, "")
        finally:
            watch.stop()
            watch.deleteLater()

    def test_read_container_size_and_no_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "links.txt"
            path.write_text("https://example.com/file\n", encoding="utf-8")
            urls, error = read_container(path, max_bytes=4)
            self.assertEqual(urls, [])
            self.assertIn("larger than", error)
            path.write_text("no links\n", encoding="utf-8")
            urls, error = read_container(path)
            self.assertEqual(urls, [])
            self.assertIn("no links", error)

    def test_read_container_does_not_truncate_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "links.txt"
            path.write_text(
                "\n".join(f"https://example.com/{index}" for index in range(1001)),
                encoding="utf-8")
            urls, error = read_container(path)
            self.assertEqual(error, "")
            self.assertEqual(len(urls), 1001)

    def test_move_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            (folder / "processed").write_text("not a directory", encoding="utf-8")
            source = folder / "links.txt"
            source.write_text("https://example.com/file\n", encoding="utf-8")
            watch, submitted, messages = self._watch(folder)
            try:
                watch.scan()
                self.assertEqual(submitted, [["https://example.com/file"]])
                self.assertTrue(source.is_file())
                self.assertIn("could not move", messages[-1][1])
            finally:
                watch.stop()
                watch.deleteLater()

    def test_read_container_reports_read_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "links.txt"
            path.write_text("https://example.com/file\n", encoding="utf-8")
            with mock.patch.object(Path, "read_text", side_effect=OSError("denied")):
                urls, error = read_container(path)
            self.assertEqual(urls, [])
            self.assertIn("cannot read", error)

    def test_fresh_urls_keeps_only_new_entries(self):
        self.assertEqual(
            fresh_urls(["https://a", "https://b"], {"https://a"}),
            ["https://b"])

    def test_link_grabber_exposes_waiting_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            grabber = LinkGrabber(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                store_path=Path(tmp) / "grabber.json",
            )
            try:
                grabber.packages = [GrabPackage(
                    key="example",
                    name="Example",
                    links=[GrabLink(url="https://example.com/file")],
                )]
                self.assertEqual(grabber.urls(), {"https://example.com/file"})
            finally:
                grabber.stop()
                grabber.deleteLater()

    @contextmanager
    def _main_window(self, tmp: str, folder: Path, *, fast: bool = False,
                     packages: list[GrabPackage] | None = None):
        settings = Settings(
            download_dir=tmp,
            folder_watch_dir=str(folder),
            tray_enabled=False,
            clipboard_monitor=False,
            close_to_tray=False,
            notify=False,
        )
        accounts = AccountStore(Path(tmp) / "accounts.json")
        manager = DownloadManager(settings, accounts, StatsTracker())
        grabber = LinkGrabber(
            settings, accounts, store_path=Path(tmp) / "grabber.json")
        if packages:
            grabber.packages = packages
        scheduler = Scheduler(ScheduleStore(Path(tmp) / "schedule.json"))
        watch_context = (mock.patch("jdlite.ui.mainwindow.FolderWatch",
                                    FastFolderWatch) if fast else nullcontext())
        with watch_context:
            window = MainWindow(
                settings, accounts, StatsTracker(), manager, grabber,
                scheduler, apply_theme(self.app, "light"))
            window.show()
            self.app.processEvents()
            try:
                yield window, grabber
            finally:
                window._really_quit = True
                window.close()
                window._ui_timer.stop()
                manager.shutdown()
                grabber.stop()
                scheduler._timer.stop()
                window.deleteLater()
                self.app.processEvents()

    def test_main_window_hands_new_links_to_the_grabber(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            source = folder / "links.txt"
            source.write_text(
                "https://example.com/known\nhttps://example.com/new\n",
                encoding="utf-8")
            submitted: list[str] = []
            with self._main_window(
                tmp, folder, fast=True,
                packages=[GrabPackage(
                    key="known",
                    name="Known",
                    links=[GrabLink(url="https://example.com/known")],
                )],
            ) as (window, grabber):
                window._analyze = (
                    lambda urls, focus=True: submitted.extend(urls))
                window._folder_watch.scan()
                self.assertEqual(submitted, ["https://example.com/new"])
                self.assertTrue(source.is_file())
                self.assertFalse(
                    (folder / "processed" / "links.txt").exists())

                grabber.packages.append(GrabPackage(
                    key="new",
                    name="New",
                    links=[GrabLink(url="https://example.com/new")],
                ))
                window._on_grab_finished(1)
                self.assertTrue(
                    (folder / "processed" / "links.txt").is_file())

                # A queued URL can become known while a grab is running.
                window.grabber._busy = True
                window._folder_watch_queue.enqueue(
                    ["https://example.com/race"], lambda: None)
                self.assertEqual(submitted, ["https://example.com/new"])
                grabber.packages.append(GrabPackage(
                    key="race",
                    name="Race",
                    links=[GrabLink(url="https://example.com/race")],
                ))
                window.grabber._busy = False
                window._folder_watch_queue.drain()
                self.assertEqual(submitted, ["https://example.com/new"])

    def test_queued_file_stays_in_the_watch_folder_when_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            source = folder / "links.txt"
            url = "https://example.com/queued"
            source.write_text(f"{url}\n", encoding="utf-8")
            submitted: list[str] = []

            with self._main_window(tmp, folder, fast=True) as (window, grabber):
                window._analyze = (
                    lambda urls, focus=True: submitted.extend(urls))
                grabber._busy = True
                window._folder_watch.scan()

                self.assertEqual(submitted, [])
                self.assertEqual(
                    window._folder_watch_queue.pending_urls(), {url})
                self.assertTrue(source.is_file())
                self.assertFalse(
                    (folder / "processed" / "links.txt").exists())

                window._really_quit = True
                window.close()

                self.assertEqual(window._folder_watch_queue.pending_urls(), set())
                self.assertFalse(window._folder_watch_queue.active)
                self.assertTrue(source.is_file())
                self.assertFalse(
                    (folder / "processed" / "links.txt").exists())

            # A later watcher, or the next start, can process the saved file.
            watch, recovered, _messages = self._watch(folder)
            try:
                watch.scan()
                self.assertEqual(recovered, [[url]])
                self.assertFalse(source.exists())
                self.assertTrue(
                    (folder / "processed" / "links.txt").is_file())
            finally:
                watch.stop()
                watch.deleteLater()

    def test_changed_file_is_reprocessed_after_the_grabber_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            source = folder / "links.txt"
            source.write_text("https://example.com/old\n", encoding="utf-8")
            submitted: list[str] = []

            with self._main_window(tmp, folder, fast=True) as (window, grabber):
                window._analyze = (
                    lambda urls, focus=True: submitted.extend(urls))
                window._folder_watch.scan()
                self.assertEqual(submitted, ["https://example.com/old"])
                self.assertTrue(source.is_file())

                source.write_text("https://example.com/new\n", encoding="utf-8")
                grabber.packages.append(GrabPackage(
                    key="old",
                    name="Old",
                    links=[GrabLink(url="https://example.com/old")],
                ))
                window._on_grab_finished(1)

                self.assertTrue(source.is_file())
                self.assertFalse(
                    (folder / "processed" / "links.txt").exists())

                window._folder_watch.scan()
                window._folder_watch.scan()
                self.assertEqual(submitted, [
                    "https://example.com/old",
                    "https://example.com/new",
                ])
                grabber.packages.append(GrabPackage(
                    key="new",
                    name="New",
                    links=[GrabLink(url="https://example.com/new")],
                ))
                window._on_grab_finished(1)

                self.assertFalse(source.exists())
                self.assertTrue(
                    (folder / "processed" / "links.txt").is_file())

    def test_file_stays_when_the_app_closes_during_analysis(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            source = folder / "links.txt"
            source.write_text("https://example.com/active\n", encoding="utf-8")
            submitted: list[str] = []

            with self._main_window(tmp, folder, fast=True) as (window, _grabber):
                window._analyze = (
                    lambda urls, focus=True: submitted.extend(urls))
                window._folder_watch.scan()

                self.assertEqual(submitted, ["https://example.com/active"])
                self.assertTrue(source.is_file())
                self.assertFalse(
                    (folder / "processed" / "links.txt").exists())

                window._really_quit = True
                window.close()

                self.assertTrue(source.is_file())
                self.assertFalse(
                    (folder / "processed" / "links.txt").exists())

    def _wait_for(self, predicate, label: str, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            QTest.qWait(50)
        self.fail(f"timed out waiting for {label}")

    def test_real_link_grabber_adds_only_the_new_link_and_processes_the_file(self):
        payload = b"folderwatch payload"
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(payload, payloads={"/known.bin": payload,
                                             "/new.bin": payload}) as server):
            folder = Path(tmp) / "watch"
            folder.mkdir()
            known_url = server.url("/known.bin")
            new_url = server.url("/new.bin")

            with self._main_window(tmp, folder) as (window, grabber):
                window._analyze([known_url])
                self._wait_for(
                    lambda: not grabber.busy and known_url in grabber.urls(),
                    "the known link")

                watcher_submitted: list[list[str]] = []
                submitted: list[list[str]] = []
                real_watch_submit = window._folder_watch._submit
                real_add_urls = grabber.add_urls

                def record_watch(urls: list[str], delivered) -> None:
                    watcher_submitted.append(list(urls))
                    real_watch_submit(urls, delivered)

                def record_add(urls: list[str]) -> int:
                    submitted.append(list(urls))
                    return real_add_urls(urls)

                with (mock.patch.object(window._folder_watch, "_submit",
                                        side_effect=record_watch),
                      mock.patch.object(grabber, "add_urls", side_effect=record_add)):
                    container = folder / "links.txt"
                    container.write_text(
                        f"{known_url}\n{new_url}\n", encoding="utf-8")
                    self._wait_for(
                        lambda: (not grabber.busy
                                 and new_url in grabber.urls()
                                 and (folder / "processed" / "links.txt").is_file()),
                        "the new link and the processed file")

                self.assertEqual(watcher_submitted, [[new_url]])
                self.assertEqual(submitted, [[new_url]])
                urls = [link.url for package in grabber.packages
                        for link in package.links]
                self.assertEqual(urls.count(known_url), 1)
                self.assertEqual(urls.count(new_url), 1)
                self.assertFalse(container.exists())
                self.assertTrue(
                    (folder / "processed" / "links.txt").is_file())

    def test_settings_dialog_persists_the_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "watch"
            folder.mkdir()
            settings = Settings(download_dir=tmp, folder_watch_dir=str(folder))
            self.assertEqual(
                Settings.from_dict(settings.to_dict()).folder_watch_dir,
                str(folder))
            dialog = SettingsDialog(Settings(download_dir=tmp), {})
            try:
                dialog.folder_watch_dir.setText(str(folder))
                dialog.accept()
                self.assertEqual(dialog.updated.folder_watch_dir, str(folder))
            finally:
                dialog.deleteLater()

    def test_settings_dialog_rejects_a_missing_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            dialog = SettingsDialog(Settings(download_dir=tmp), {})
            try:
                dialog.folder_watch_dir.setText(str(missing))
                with mock.patch.object(QMessageBox, "warning") as warning:
                    dialog.accept()
                warning.assert_called_once()
                self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
            finally:
                dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
