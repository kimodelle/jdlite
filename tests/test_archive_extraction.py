"""End-to-end archive extraction behavior added for the password/target pass."""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

# Isolate every XDG path before the application modules resolve them.
_TMP = Path(tempfile.mkdtemp(prefix="jdlite-archive-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))

from PyQt6.QtCore import QEvent
from PyQt6.QtGui import QContextMenuEvent
from PyQt6.QtWidgets import QApplication, QMenu

import jdlite.manager as manager_module
from jdlite.accounts import AccountStore
from jdlite.archive import extract_archive, rar_tool_installed
from jdlite.config import Settings
from jdlite.grabber import LinkGrabber
from jdlite.manager import DownloadManager
from jdlite.models import EXTRACTION_FAILED, State
from jdlite.scheduler import Scheduler, ScheduleStore
from jdlite.stats import StatsTracker
from jdlite.theme import apply_theme
from jdlite.ui.downloadview import DownloadTree
from jdlite.ui.mainwindow import MainWindow
from jdlite.ui.settings_dialog import SettingsDialog

DATA_DIR = Path(__file__).with_name("data")
COLORS = {
    "text": "#ffffff", "dim": "#888888", "positive": "#33cc33",
    "negative": "#cc3333", "warning": "#cc9900", "accent": "#3399ff",
    "selection": "#335577", "base": "#222222",
}


def _zip(path: Path, name: str = "payload.txt", payload: bytes = b"inside") -> None:
    with zipfile.ZipFile(path, "w") as handle:
        handle.writestr(name, payload)


def _seven_zip() -> str:
    seven = shutil.which("7z") or shutil.which("7zz")
    if not seven:
        raise unittest.SkipTest("7-Zip is needed to build an encrypted test archive")
    return seven


def _encrypted_zip(directory: Path) -> Path:
    seven = _seven_zip()
    (directory / "payload.txt").write_text("secret payload", encoding="utf-8")
    archive = directory / "secret.zip"
    subprocess.run(
        [seven, "a", "-tzip", "-psecret", str(archive), "payload.txt"],
        cwd=directory, check=True, capture_output=True,
    )
    return archive


def _encrypted_7z(directory: Path) -> Path:
    seven = _seven_zip()
    (directory / "payload.txt").write_text("seven-secret", encoding="utf-8")
    archive = directory / "secret.7z"
    subprocess.run(
        [seven, "a", "-t7z", "-psecret", str(archive), "payload.txt"],
        cwd=directory, check=True, capture_output=True,
    )
    return archive


class ArchiveTargetTest(unittest.TestCase):
    def test_extracts_into_the_configured_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "sample.zip"
            _zip(archive)
            target = root / "elsewhere"

            ok, message = extract_archive(archive, target_dir=target)

            self.assertTrue(ok, message)
            self.assertEqual((target / "sample" / "payload.txt").read_text(), "inside")
            self.assertFalse((root / "sample").exists())

    def test_compressed_tar_uses_the_configured_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "sample.tar.gz"
            payload = b"tar payload"
            with tarfile.open(archive, "w:gz") as handle:
                info = tarfile.TarInfo("inside.txt")
                info.size = len(payload)
                handle.addfile(info, io.BytesIO(payload))
            target = root / "target"

            ok, message = extract_archive(archive, target_dir=target)

            self.assertTrue(ok, message)
            self.assertEqual((target / "sample" / "inside.txt").read_bytes(), payload)

    def test_existing_non_empty_target_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "sample.zip"
            _zip(archive)
            target = root / "sample"
            target.mkdir()
            (target / "keep.txt").write_text("keep me")

            ok, message = extract_archive(archive, target_dir=root)

            self.assertFalse(ok)
            self.assertIn("already exists", message)
            self.assertEqual((target / "keep.txt").read_text(), "keep me")
            self.assertFalse((target / "payload.txt").exists())

    def test_source_folder_mode_moves_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "sample.zip"
            _zip(archive)
            target = root / "out"
            target.mkdir()

            ok, message = extract_archive(
                archive, subfolder=False, target_dir=target)

            self.assertTrue(ok, message)
            self.assertEqual((target / "payload.txt").read_text(), "inside")
            self.assertEqual(list(target.glob(".jdlite-extract-*")), [])

    def test_source_folder_mode_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "sample.zip"
            _zip(archive)
            target = root / "out"
            target.mkdir()
            (target / "payload.txt").write_text("keep me")

            ok, message = extract_archive(
                archive, subfolder=False, target_dir=target)

            self.assertFalse(ok)
            self.assertIn("overwrite", message)
            self.assertEqual((target / "payload.txt").read_text(), "keep me")
            self.assertEqual(list(target.glob(".jdlite-extract-*")), [])

    def test_invalid_target_is_a_clean_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "sample.zip"
            _zip(archive)
            blocked = root / "not-a-folder"
            blocked.write_text("file")

            ok, message = extract_archive(archive, target_dir=blocked / "out")

            self.assertFalse(ok)
            self.assertIn("cannot create", message)
            self.assertTrue(archive.exists())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root ignores directory permissions")
    def test_unwritable_target_is_a_clean_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "sample.zip"
            _zip(archive)
            target = root / "readonly"
            target.mkdir()
            target.chmod(0o500)
            try:
                ok, message = extract_archive(archive, target_dir=target)
            finally:
                target.chmod(0o700)

            self.assertFalse(ok)
            self.assertIn("cannot create", message)
            self.assertTrue(archive.exists())
            self.assertEqual(list(target.iterdir()), [])


class ArchivePasswordTest(unittest.TestCase):
    def test_password_list_is_tried_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = _encrypted_zip(root)

            ok, message = extract_archive(
                archive, target_dir=root / "dest", passwords=["wrong", "secret"])

            self.assertTrue(ok, message)
            self.assertEqual(
                (root / "dest" / "secret" / "payload.txt").read_text(),
                "secret payload",
            )

    def test_wrong_password_leaves_a_clear_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = _encrypted_zip(root)

            ok, message = extract_archive(
                archive, target_dir=root / "dest", passwords=["wrong"])

            self.assertFalse(ok)
            lowered = message.lower()
            self.assertTrue("password" in lowered or "passphrase" in lowered, message)
            self.assertFalse((root / "dest" / "secret" / "payload.txt").exists())
            self.assertTrue(archive.exists())

    def test_missing_password_is_a_clean_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = _encrypted_zip(root)

            ok, message = extract_archive(archive, target_dir=root / "dest")

            self.assertFalse(ok)
            self.assertIn("password", message.lower())
            self.assertTrue(archive.exists())

    def test_unzip_command_always_has_a_password_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "plain.zip"
            _zip(archive)
            commands = []

            def fake_run(command, _log_line):
                commands.append(list(command))
                return False, "unable to get password"

            with (mock.patch("jdlite.archive.shutil.which",
                             side_effect=lambda name: "/usr/bin/unzip"
                             if name == "unzip" else None),
                  mock.patch("jdlite.archive._seven_zip", return_value=""),
                  mock.patch("jdlite.archive.libarchive.available",
                             return_value=False),
                  mock.patch("jdlite.archive._run", side_effect=fake_run)):
                ok, _message = extract_archive(archive, target_dir=root / "dest")

            self.assertFalse(ok)
            self.assertTrue(commands)
            command = commands[0]
            self.assertIn("-P", command)
            self.assertEqual(command[command.index("-P") + 1], "")

    def test_encrypted_7z_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = _encrypted_7z(root)

            ok, message = extract_archive(
                archive, target_dir=root / "dest", passwords=["wrong", "secret"])

            self.assertTrue(ok, message)
            self.assertEqual(
                (root / "dest" / "secret" / "payload.txt").read_text(),
                "seven-secret",
            )

    def test_encrypted_rar_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = DATA_DIR / "rar4-encrypted.rar"

            ok, message = extract_archive(
                archive, target_dir=root / "dest", passwords=["wrong", "12345678"])

            self.assertTrue(ok, message)
            target = root / "dest" / "rar4-encrypted"
            self.assertEqual((target / "foo.txt").read_text(), "data of foo.txt\n")
            self.assertEqual((target / "bar.txt").read_text(), "data of bar.txt\n")

    def test_source_folder_wrong_password_leaves_no_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = _encrypted_zip(root)
            target = root / "out"
            target.mkdir()

            ok, message = extract_archive(
                archive, subfolder=False, target_dir=target, passwords=["wrong"])

            self.assertFalse(ok)
            self.assertIn("password", message.lower())
            self.assertFalse((target / "payload.txt").exists())
            self.assertEqual(list(target.glob(".jdlite-extract-*")), [])
            self.assertTrue(archive.exists())


class ArchiveSafetyTest(unittest.TestCase):
    def test_corrupt_xz_returns_a_failure_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "bad.xz"
            archive.write_bytes(b"\xfd7zXZ\x00broken")
            target = root / "out"

            ok, message = extract_archive(archive, target_dir=target)

            self.assertFalse(ok)
            self.assertTrue(message)
            self.assertFalse((target / "bad").exists())

    def test_corrupt_zip_reports_a_real_archive_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "bad.zip"
            archive.write_bytes(b"PK\x03\x04broken")

            ok, message = extract_archive(archive, target_dir=root / "out")

            self.assertFalse(ok)
            lowered = message.lower()
            self.assertTrue(any(word in lowered for word in
                                ("truncated", "corrupt", "unexpected", "invalid")),
                            message)

    def test_path_traversal_is_rejected_before_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "evil.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("../escape.txt", "payload")

            ok, message = extract_archive(archive, target_dir=root / "dest")

            self.assertFalse(ok)
            self.assertIn("unsafe path", message)
            self.assertFalse((root / "escape.txt").exists())
            self.assertFalse((root / "dest" / "evil").exists())

    def test_nested_archive_inside_output_is_not_recursively_extracted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = io.BytesIO()
            with zipfile.ZipFile(nested, "w") as handle:
                handle.writestr("nested.txt", "nested")
            archive = root / "outer.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("nested.zip", nested.getvalue())

            ok, message = extract_archive(archive)

            self.assertTrue(ok, message)
            self.assertTrue((root / "outer" / "nested.zip").is_file())
            self.assertFalse((root / "outer" / "nested").exists())


class ManagerExtractionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.config_tmp = tempfile.TemporaryDirectory()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config_patch = mock.patch(
            "jdlite.manager.config_dir",
            return_value=Path(self.config_tmp.name) / "config",
        )
        self.config_patch.start()
        self.manager: DownloadManager | None = None

    def tearDown(self) -> None:
        if self.manager is not None:
            self.manager.shutdown()
        self.config_patch.stop()
        self.tmp.cleanup()
        self.config_tmp.cleanup()

    def _manager(self, **overrides) -> DownloadManager:
        settings = Settings(download_dir=str(self.root))
        settings.max_concurrent = 1
        settings.auto_extract = True
        settings.extract_target_dir = str(self.root / "out")
        for name, value in overrides.items():
            setattr(settings, name, value)
        self.manager = DownloadManager(
            settings,
            AccountStore(self.root / "accounts.json"),
            StatsTracker(),
        )
        return self.manager

    def _finish(self, archive: Path, name: str = "archive.zip"):
        assert self.manager is not None
        package = self.manager.add_package("Archive")
        link = self.manager.add_link(
            package, url=f"http://example.invalid/{name}", name=name,
            size=archive.stat().st_size,
        )
        self.assertIsNotNone(link)
        link.path = str(archive)
        link.state = State.FINISHED
        self.manager._on_done(package, link, str(archive), archive.stat().st_size, {})
        if not self.manager.settings.auto_extract:
            return link
        deadline = time.time() + 20
        while time.time() < deadline:
            for thread in list(self.manager._archive_pool):
                thread.join(timeout=10)
            self.manager.tick()
            if link.state == State.FINISHED and link.meta.get("extracted") is not None:
                break
            if link.state == State.FINISHED and EXTRACTION_FAILED in link.error:
                break
            time.sleep(0.01)
        return link

    def test_auto_extract_on_uses_the_target_folder(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        manager = self._manager()

        link = self._finish(archive)

        self.assertEqual(link.state, State.FINISHED)
        self.assertTrue(link.meta.get("extracted"))
        self.assertEqual(
            (self.root / "out" / "archive" / "payload.txt").read_text(), "inside")
        self.assertIn("extracted", link.comment)
        self.assertTrue(archive.exists())
        self.assertEqual(manager.pending_count(), 0)

    def test_auto_extract_off_leaves_the_archive_alone(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        self._manager(auto_extract=False)

        link = self._finish(archive)

        self.assertEqual(link.state, State.FINISHED)
        self.assertFalse((self.root / "out" / "archive").exists())
        self.assertTrue(archive.exists())
        self.assertNotIn("extracted", link.comment)

    def test_delete_archive_after_successful_extraction(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        self._manager(extract_delete_archive=True)

        link = self._finish(archive)

        self.assertEqual(link.state, State.FINISHED)
        self.assertFalse(archive.exists())
        target = self.root / "out" / "archive"
        self.assertEqual((target / "payload.txt").read_text(), "inside")
        self.assertEqual(Path(link.path), target)

    def test_wrong_password_is_visible_and_does_not_wedge_the_queue(self):
        archive = _encrypted_zip(self.root)
        manager = self._manager(extract_passwords=["wrong"])

        link = self._finish(archive, name="secret.zip")

        self.assertEqual(link.state, State.FINISHED)
        self.assertIn(EXTRACTION_FAILED, link.error)
        self.assertIn(EXTRACTION_FAILED, link.comment)
        self.assertTrue(archive.exists())
        self.assertFalse((self.root / "out" / "secret" / "payload.txt").exists())
        self.assertEqual(manager.pending_count(), 0)

    def test_corrupt_tar_is_visible_and_does_not_wedge_the_queue(self):
        archive = self.root / "broken.tar.gz"
        archive.write_bytes(b"\x1f\x8b\x08\x00broken and truncated")
        manager = self._manager()

        link = self._finish(archive, name="broken.tar.gz")

        self.assertEqual(link.state, State.FINISHED)
        self.assertIn(EXTRACTION_FAILED, link.error)
        self.assertEqual(manager.pending_count(), 0)
        self.assertTrue(archive.exists())

    def _wait_for_extraction(self, link) -> None:
        assert self.manager is not None
        deadline = time.time() + 20
        while time.time() < deadline:
            for thread in list(self.manager._archive_pool):
                thread.join(timeout=10)
            self.manager.tick()
            if (link.meta.get("extracted") is not None
                    or EXTRACTION_FAILED in link.error):
                break
            time.sleep(0.01)

    def test_extract_now_reuses_the_target_folder_and_password_list(self):
        archive = _encrypted_zip(self.root)
        manager = self._manager(auto_extract=False,
                                extract_passwords=["wrong", "secret"])

        link = self._finish(archive, name="secret.zip")

        self.assertEqual(link.state, State.FINISHED)
        self.assertFalse((self.root / "out" / "secret").exists())
        self.assertTrue(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 1)
        self._wait_for_extraction(link)

        self.assertEqual(link.state, State.FINISHED)
        self.assertTrue(link.meta.get("extracted"))
        self.assertEqual(link.error, "")
        self.assertIn("extracted", link.comment)
        self.assertEqual(
            (self.root / "out" / "secret" / "payload.txt").read_text(),
            "secret payload",
        )
        self.assertTrue(archive.exists())

    def test_extract_now_retries_after_a_wrong_password(self):
        archive = _encrypted_zip(self.root)
        manager = self._manager(extract_passwords=["wrong"])
        link = self._finish(archive, name="secret.zip")
        self.assertIn(EXTRACTION_FAILED, link.error)
        self.assertFalse((self.root / "out" / "secret" / "payload.txt").exists())

        manager.settings.extract_passwords = ["secret"]
        self.assertEqual(manager.extract_now([link.uid]), 1)
        self._wait_for_extraction(link)

        self.assertEqual(link.state, State.FINISHED)
        self.assertFalse(link.extraction_failed)
        self.assertEqual(link.error, "")
        self.assertTrue(link.meta.get("extracted"))
        self.assertNotIn(EXTRACTION_FAILED, link.comment.split("  "))
        self.assertIn("extracted", link.comment.split("  "))
        self.assertEqual(
            (self.root / "out" / "secret" / "payload.txt").read_text(),
            "secret payload",
        )

    def test_extract_now_accepts_an_imported_local_archive(self):
        archive = self.root / "local.zip"
        _zip(archive)
        manager = self._manager(auto_extract=False)
        package = manager.add_package("Local")
        link = manager.add_link(
            package, url=str(archive), name="local.zip",
            engine="file", host="local",
        )
        self.assertIsNotNone(link)
        self.assertEqual(link.state, State.SKIPPED)
        self.assertEqual(link.size, archive.stat().st_size)

        self.assertTrue(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 1)
        self._wait_for_extraction(link)

        self.assertEqual(link.state, State.FINISHED)
        self.assertTrue(link.meta.get("extracted"))
        self.assertEqual(
            (self.root / "out" / "local" / "payload.txt").read_text(), "inside")
        self.assertFalse(manager.can_extract_now(link.uid))

    def test_extract_now_withholds_a_preexisting_non_empty_target(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        manager = self._manager(auto_extract=False)
        link = self._finish(archive, name="archive.zip")
        target = self.root / "out" / "archive"
        target.mkdir(parents=True)
        (target / "keep.txt").write_text("keep me")

        self.assertFalse(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 0)
        self.assertEqual(link.state, State.FINISHED)
        self.assertEqual(link.error, "")
        self.assertIsNone(link.meta.get("extracted"))
        self.assertEqual((target / "keep.txt").read_text(), "keep me")
        self.assertFalse((target / "payload.txt").exists())

        # A caller that bypasses the availability gate still gets the same
        # safe refusal from the extraction pipeline.
        ok, message = extract_archive(archive, target_dir=self.root / "out")
        self.assertFalse(ok)
        self.assertIn("already exists", message)
        self.assertEqual((target / "keep.txt").read_text(), "keep me")
        self.assertFalse((target / "payload.txt").exists())

        # Removing the collision makes the action usable again.
        shutil.rmtree(target)
        self.assertTrue(manager.can_extract_now(link.uid))

    def test_extract_now_keeps_source_folder_mode_eligible(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        manager = self._manager(auto_extract=False, extract_subfolder=False,
                                extract_target_dir="")
        link = self._finish(archive, name="archive.zip")

        # The download folder already contains the archive; that must not be
        # mistaken for a subfolder-mode collision.
        self.assertTrue(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 1)
        self._wait_for_extraction(link)

        self.assertTrue(link.meta.get("extracted"))
        self.assertEqual((self.root / "payload.txt").read_text(), "inside")
        self.assertFalse(manager.can_extract_now(link.uid))

    def test_extract_now_keeps_source_folder_mode_with_configured_target(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        manager = self._manager(auto_extract=False, extract_subfolder=False,
                                extract_target_dir=str(self.root / "out"))
        link = self._finish(archive, name="archive.zip")

        self.assertTrue(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 1)
        self._wait_for_extraction(link)

        self.assertTrue(link.meta.get("extracted"))
        self.assertEqual((self.root / "out" / "payload.txt").read_text(), "inside")
        self.assertFalse(manager.can_extract_now(link.uid))

    def test_extract_now_withholds_a_broken_symlink_target(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        manager = self._manager(auto_extract=False)
        link = self._finish(archive, name="archive.zip")
        target = self.root / "out" / "archive"
        target.parent.mkdir(parents=True)
        missing = self.root / "missing-target"
        target.symlink_to(missing)

        # A dangling link is not exists(), but creating the folder would fail.
        self.assertFalse(target.exists())
        self.assertTrue(target.is_symlink())
        self.assertFalse(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 0)
        self.assertEqual(link.error, "")
        self.assertFalse(missing.exists())

        ok, _message = extract_archive(archive, target_dir=self.root / "out")
        self.assertFalse(ok)
        self.assertTrue(target.is_symlink())
        self.assertFalse(missing.exists())

        target.unlink()
        self.assertTrue(manager.can_extract_now(link.uid))

    def test_extract_now_withholds_a_file_target(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        manager = self._manager(auto_extract=False)
        link = self._finish(archive, name="archive.zip")
        target = self.root / "out" / "archive"
        target.parent.mkdir(parents=True)
        target.write_text("not a folder")

        self.assertFalse(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 0)
        self.assertEqual(link.error, "")
        self.assertTrue(target.is_file())

        ok, _message = extract_archive(archive, target_dir=self.root / "out")
        self.assertFalse(ok)
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_text(), "not a folder")

        target.unlink()
        self.assertTrue(manager.can_extract_now(link.uid))

    def test_extract_now_is_unavailable_while_the_output_exists(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        manager = self._manager(auto_extract=False)
        link = self._finish(archive, name="archive.zip")
        self.assertEqual(manager.extract_now([link.uid]), 1)
        self._wait_for_extraction(link)
        self.assertTrue(link.meta.get("extracted"))

        self.assertFalse(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 0)
        self.assertEqual(link.state, State.FINISHED)
        self.assertNotIn(EXTRACTION_FAILED, link.error)

        shutil.rmtree(self.root / "out" / "archive")
        self.assertTrue(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 1)
        self._wait_for_extraction(link)
        self.assertEqual(link.comment.split("  ").count("extracted"), 1)
        self.assertEqual(
            (self.root / "out" / "archive" / "payload.txt").read_text(), "inside")

    def test_extract_now_refuses_rows_that_are_not_finished_archives(self):
        manager = self._manager(auto_extract=False)
        package = manager.add_package("Files")
        note = self.root / "note.txt"
        note.write_text("not an archive")
        link = manager.add_link(package, url="http://example.invalid/note.txt",
                                name="note.txt", size=note.stat().st_size)
        self.assertIsNotNone(link)
        link.path = str(note)

        self.assertFalse(manager.can_extract_now(link.uid))
        self.assertEqual(manager.extract_now([link.uid]), 0)
        self.assertEqual(link.state, State.QUEUED)

        link.state = State.FINISHED
        self.assertFalse(manager.can_extract_now(link.uid))
        archive = self.root / "archive.zip"
        _zip(archive)
        link.path = str(archive)
        self.assertTrue(manager.can_extract_now(link.uid))
        link.state = State.EXTRACTING
        self.assertFalse(manager.can_extract_now(link.uid))
        link.state = State.FINISHED
        link.path = str(self.root / "missing.zip")
        self.assertFalse(manager.can_extract_now(link.uid))

    def test_extract_now_waits_for_every_multi_volume_part(self):
        manager = self._manager(auto_extract=False)
        package = manager.add_package("Set")
        first = manager.add_link(package,
                                 url="http://example.invalid/show.part1.rar",
                                 name="show.part1.rar")
        second = manager.add_link(package,
                                  url="http://example.invalid/show.part2.rar",
                                  name="show.part2.rar")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        for link in (first, second):
            path = self.root / link.name
            path.write_bytes(b"volume")
            link.path = str(path)
        first.state = State.FINISHED

        self.assertFalse(manager.can_extract_now(first.uid))
        self.assertEqual(manager.extract_now([first.uid]), 0)

        second.state = State.FINISHED
        self.assertTrue(manager.can_extract_now(first.uid))
        self.assertTrue(manager.can_extract_now(second.uid))

        Path(first.path).unlink()
        self.assertFalse(manager.can_extract_now(second.uid))
        self.assertEqual(manager.extract_now([second.uid]), 0)

    def test_extract_now_starts_a_set_once_from_volume_one(self):
        manager = self._manager(auto_extract=False)
        package = manager.add_package("Set")
        first = manager.add_link(package,
                                 url="http://example.invalid/show.part1.rar",
                                 name="show.part1.rar")
        second = manager.add_link(package,
                                  url="http://example.invalid/show.part2.rar",
                                  name="show.part2.rar")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        for link in (first, second):
            path = self.root / link.name
            path.write_bytes(b"volume")
            link.path = str(path)
            link.state = State.FINISHED

        with mock.patch.object(manager, "_start_extraction") as start:
            self.assertEqual(manager.extract_now([second.uid, first.uid]), 1)

        start.assert_called_once()
        self.assertIs(start.call_args.args[0], first)
        self.assertEqual(start.call_args.kwargs, {"manual": True})

    @unittest.skipUnless(rar_tool_installed(),
                         "a RAR-capable tool is required for the live set")
    def test_extract_now_marks_every_volume_of_an_extracted_set(self):
        manager = self._manager(auto_extract=False)
        package = manager.add_package("Set")
        links = []
        for part in (1, 2, 3):
            name = f"rar3-vols.part{part}.rar"
            path = self.root / name
            path.write_bytes((DATA_DIR / name).read_bytes())
            link = manager.add_link(package, url=f"http://example.invalid/{name}",
                                    name=name, size=path.stat().st_size)
            self.assertIsNotNone(link)
            link.path = str(path)
            link.state = State.FINISHED
            links.append(link)

        self.assertEqual(manager.extract_now([links[1].uid]), 1)
        self._wait_for_extraction(links[0])

        self.assertTrue(all(link.meta.get("extracted") for link in links))
        self.assertFalse(any(link.extraction_failed for link in links))
        self.assertFalse(manager.can_extract_now(links[1].uid))
        self.assertEqual(manager.extract_now([links[1].uid]), 0)
        self.assertTrue(
            (self.root / "out" / "rar3-vols" / "vols" / "bigfile.txt").is_file())

    def test_extract_now_recognizes_a_set_extracted_by_an_older_build(self):
        manager = self._manager(auto_extract=False)
        package = manager.add_package("Legacy")
        links = []
        for part in (1, 2, 3):
            name = f"show.part{part}.rar"
            path = self.root / name
            path.write_bytes(b"volume")
            link = manager.add_link(package, url=f"http://example.invalid/{name}",
                                    name=name, size=path.stat().st_size)
            self.assertIsNotNone(link)
            link.path = str(path)
            link.state = State.FINISHED
            links.append(link)
        links[0].meta["extracted"] = True
        target = self.root / "out" / "show"
        target.mkdir(parents=True)
        (target / "payload.txt").write_text("extracted earlier")

        self.assertFalse(manager.can_extract_now(links[1].uid))
        self.assertEqual(manager.extract_now([links[1].uid]), 0)
        self.assertFalse(any(link.extraction_failed for link in links))

        shutil.rmtree(target)
        self.assertTrue(manager.can_extract_now(links[1].uid))

    def test_extract_now_starts_each_selected_archive(self):
        first_archive = self.root / "one.zip"
        second_archive = self.root / "two.zip"
        _zip(first_archive, name="one.txt")
        _zip(second_archive, name="two.txt")
        manager = self._manager(auto_extract=False)
        first = self._finish(first_archive, name="one.zip")
        second = self._finish(second_archive, name="two.zip")

        self.assertEqual(manager.extract_now([first.uid, second.uid]), 2)
        self._wait_for_extraction(first)
        self._wait_for_extraction(second)

        self.assertTrue(first.meta.get("extracted"))
        self.assertTrue(second.meta.get("extracted"))
        self.assertEqual((self.root / "out" / "one" / "one.txt").read_text(),
                         "inside")
        self.assertEqual((self.root / "out" / "two" / "two.txt").read_text(),
                         "inside")

    def test_extract_now_does_not_repeat_the_completion_notice(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        manager = self._manager(auto_extract=False)
        notices: list[str] = []
        manager.notification.connect(lambda title, _text: notices.append(title))
        link = self._finish(archive, name="archive.zip")
        self.assertEqual(notices, ["Downloads finished"])

        self.assertEqual(manager.extract_now([link.uid]), 1)
        self._wait_for_extraction(link)

        self.assertTrue(link.meta.get("extracted"))
        self.assertEqual(notices, ["Downloads finished"])

    def test_source_mode_extraction_resumes_after_restart(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        target = self.root / "out"
        target.mkdir()
        manager = self._manager(extract_subfolder=False)
        package = manager.add_package("Restart")
        link = manager.add_link(
            package, url="http://example.invalid/archive.zip",
            name="archive.zip", size=archive.stat().st_size)
        self.assertIsNotNone(link)
        link.path = str(archive)
        link.state = State.EXTRACTING
        manager.save()
        manager.shutdown()

        self.manager = DownloadManager(
            manager.settings,
            AccountStore(self.root / "accounts.json"),
            StatsTracker(),
        )
        deadline = time.time() + 20
        restored = self.manager.lookup(link.uid)[1]
        while time.time() < deadline:
            for thread in list(self.manager._archive_pool):
                thread.join(timeout=10)
            self.manager.tick()
            if restored.state == State.FINISHED and (target / "payload.txt").exists():
                break
            time.sleep(0.01)

        self.assertEqual(restored.state, State.FINISHED)
        self.assertEqual((target / "payload.txt").read_text(), "inside")


class ExtractNowMenuTest(unittest.TestCase):
    """A finished row's Extract now entry and its MainWindow dispatch."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.config_tmp = tempfile.TemporaryDirectory()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config_patch = mock.patch(
            "jdlite.manager.config_dir",
            return_value=Path(self.config_tmp.name) / "config",
        )
        self.config_patch.start()
        settings = Settings(download_dir=str(self.root))
        settings.auto_extract = False
        self.manager = DownloadManager(
            settings, AccountStore(self.root / "accounts.json"), StatsTracker())
        self.tree = DownloadTree(self.manager, COLORS)

    def tearDown(self) -> None:
        self.manager.shutdown()
        self.config_patch.stop()
        self.tmp.cleanup()
        self.config_tmp.cleanup()

    def _link(self, name: str, *, state: str = State.FINISHED):
        path = self.root / name
        if not path.exists():
            path.write_bytes(b"payload")
        package = self.manager.add_package("Archives")
        link = self.manager.add_link(
            package, url=f"http://example.invalid/{name}", name=name,
            size=path.stat().st_size)
        self.assertIsNotNone(link)
        link.path = str(path)
        link.state = state
        self.tree.rebuild()
        return link

    def _open_menu(self, *links) -> tuple[dict, list[tuple[str, list[str]]]]:
        self.tree.clearSelection()
        for link in links:
            self.tree._link_items[link.uid].setSelected(True)
        item = self.tree._link_items[links[0].uid]
        entries: dict = {}

        def choose(menu: QMenu, *_args, **_kwargs) -> None:
            for entry in menu.actions():
                entries[entry.text()] = entry
            action = entries.get("Extract now")
            if action is not None and action.isEnabled():
                action.trigger()

        seen: list[tuple[str, list[str]]] = []
        self.tree.contextAction.connect(
            lambda action, uids: seen.append((action, list(uids))))
        with mock.patch.object(QMenu, "exec", choose):
            self.tree._show_menu(self.tree.visualItemRect(item).center())
        return entries, seen

    def test_finished_archive_offers_an_enabled_extract_now(self):
        archive = self.root / "archive.zip"
        _zip(archive)
        link = self._link("archive.zip")

        entries, seen = self._open_menu(link)

        self.assertIn("Extract now", entries)
        self.assertTrue(entries["Extract now"].isEnabled())
        self.assertEqual(seen, [("extract_now", [link.uid])])

    def test_imported_local_archives_follow_the_target_collision_gate(self):
        _zip(self.root / "clean.zip")
        _zip(self.root / "collision.zip")
        target = self.root / "collision"
        target.mkdir()
        (target / "keep.txt").write_text("keep me")
        package = self.manager.add_package("Local")
        clean = self.manager.add_link(
            package, url=str(self.root / "clean.zip"), name="clean.zip",
            size=(self.root / "clean.zip").stat().st_size,
            engine="file", host="local",
        )
        collision = self.manager.add_link(
            package, url=str(self.root / "collision.zip"), name="collision.zip",
            size=(self.root / "collision.zip").stat().st_size,
            engine="file", host="local",
        )
        self.assertIsNotNone(clean)
        self.assertIsNotNone(collision)
        self.assertEqual(clean.state, State.SKIPPED)
        self.assertEqual(collision.state, State.SKIPPED)
        self.tree.rebuild()

        entries, seen = self._open_menu(clean)
        self.assertIn("Extract now", entries)
        self.assertTrue(entries["Extract now"].isEnabled())
        self.assertEqual(seen, [("extract_now", [clean.uid])])

        entries, seen = self._open_menu(collision)
        self.assertIn("Extract now", entries)
        self.assertFalse(entries["Extract now"].isEnabled())
        self.assertEqual(seen, [])
        self.assertEqual((target / "keep.txt").read_text(), "keep me")

    def test_multi_selection_offers_extract_now_for_any_eligible_row(self):
        for name in ("one.zip", "two.zip"):
            _zip(self.root / name, name=name.replace(".zip", ".txt"))
        first = self._link("one.zip")
        second = self._link("two.zip")

        entries, seen = self._open_menu(first, second)

        self.assertTrue(entries["Extract now"].isEnabled())
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "extract_now")
        self.assertCountEqual(seen[0][1], [first.uid, second.uid])

    def test_unfinished_or_non_archive_rows_disable_extract_now(self):
        note = self._link("note.txt")
        entries, seen = self._open_menu(note)
        self.assertIn("Extract now", entries)
        self.assertFalse(entries["Extract now"].isEnabled())
        self.assertEqual(seen, [])

        queued = self._link("queued.zip", state=State.QUEUED)
        entries, seen = self._open_menu(queued)
        self.assertFalse(entries["Extract now"].isEnabled())
        self.assertEqual(seen, [])

    def test_mainwindow_routes_extract_now_to_the_manager(self):
        manager = mock.Mock()
        window = mock.Mock()
        window.manager = manager

        MainWindow._on_tree_action(window, "extract_now", ["link-uid"])

        manager.extract_now.assert_called_once_with(["link-uid"])


class ExtractNowMainWindowTest(unittest.TestCase):
    """Drive the real MainWindow row menu against real archive fixtures."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    @contextmanager
    def _window(self, root: Path, config: Path, **overrides):
        config.mkdir(parents=True, exist_ok=True)
        settings = Settings(download_dir=str(root))
        settings.auto_extract = False
        settings.tray_enabled = False
        settings.clipboard_monitor = False
        settings.close_to_tray = False
        settings.max_concurrent = 1
        for name, value in overrides.items():
            setattr(settings, name, value)
        with (mock.patch("jdlite.manager.config_dir", return_value=config),
              mock.patch("jdlite.ui.mainwindow.config_dir", return_value=config)):
            accounts = AccountStore(root / "accounts.json")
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

    def _finish(self, window, manager, name: str):
        path = Path(manager.settings.download_dir) / name
        package = manager.add_package("UI")
        link = manager.add_link(
            package, url=f"http://example.invalid/{name}", name=name,
            size=path.stat().st_size)
        self.assertIsNotNone(link)
        link.path = str(path)
        link.state = State.FINISHED
        manager._on_done(package, link, str(path), path.stat().st_size, {})
        window.tree.rebuild()
        self.app.processEvents()
        return link

    def _trigger_menu(self, window, links) -> bool:
        """Open the real row menu and trigger Extract now when it is enabled."""
        tree = window.tree
        tree.clearSelection()
        items = []
        for link in links:
            item = tree._link_items[link.uid]
            item.setSelected(True)
            items.append(item)
        position = tree.visualItemRect(items[-1]).center()
        seen = {"entry": False, "enabled": False}

        def choose(menu: QMenu, *_args, **_kwargs) -> None:
            entries = {entry.text(): entry for entry in menu.actions()}
            entry = entries.get("Extract now")
            seen["entry"] = entry is not None
            seen["enabled"] = bool(entry and entry.isEnabled())
            if seen["enabled"]:
                entry.trigger()

        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, position,
                                  tree.viewport().mapToGlobal(position))
        with mock.patch.object(QMenu, "exec", choose):
            QApplication.sendEvent(tree.viewport(), event)
        self.assertTrue(seen["entry"], "the row menu has no Extract now entry")
        return seen["enabled"]

    def _drain(self, manager) -> None:
        for thread in list(manager._archive_pool):
            thread.join(timeout=60)
        manager.tick()
        self.app.processEvents()

    def test_menu_extracts_a_multi_selection_and_keeps_the_notice_single(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _zip(root / "one.zip", name="one.txt")
            _zip(root / "two.zip", name="two.txt")
            with self._window(root, root / "config",
                              extract_target_dir=str(root / "out")) as (window, manager):
                notices: list[str] = []
                manager.notification.connect(
                    lambda title, _text: notices.append(title))
                first = self._finish(window, manager, "one.zip")
                second = self._finish(window, manager, "two.zip")
                before = list(notices)
                self.assertTrue(before, "finishing a download must announce it")

                self.assertTrue(self._trigger_menu(window, [first, second]))
                self._drain(manager)

                self.assertEqual(notices, before,
                                 "manual extraction repeated the completion notice")
                for link, stem in ((first, "one"), (second, "two")):
                    self.assertTrue(link.meta.get("extracted"))
                    self.assertEqual(link.state, State.FINISHED)
                    self.assertEqual(
                        (root / "out" / stem / f"{stem}.txt").read_text(), "inside")
                    self.assertFalse(self._trigger_menu(window, [link]))

    def test_menu_disables_ineligible_rows_and_skips_them_in_a_mixed_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _zip(root / "archive.zip")
            (root / "note.txt").write_text("not an archive")
            _zip(root / "queued.zip")
            with self._window(root, root / "config",
                              extract_target_dir=str(root / "out")) as (window, manager):
                archive = self._finish(window, manager, "archive.zip")
                note = self._finish(window, manager, "note.txt")
                queued = self._finish(window, manager, "queued.zip")
                queued.state = State.QUEUED

                self.assertFalse(self._trigger_menu(window, [note]))
                self.assertFalse(self._trigger_menu(window, [queued]))

                self.assertTrue(self._trigger_menu(window, [archive, note]))
                self._drain(manager)

                self.assertTrue(archive.meta.get("extracted"))
                self.assertFalse(note.meta.get("extracted"))
                self.assertEqual(note.state, State.FINISHED)
                self.assertEqual(
                    (root / "out" / "archive" / "payload.txt").read_text(),
                    "inside")

    @unittest.skipUnless(shutil.which("7z") or shutil.which("7zz"),
                         "7-Zip is needed to build an encrypted test archive")
    def test_menu_uses_the_password_list_and_retries_after_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = _encrypted_zip(root)
            with self._window(root, root / "config",
                              extract_target_dir=str(root / "out"),
                              extract_passwords=["wrong"]) as (window, manager):
                link = self._finish(window, manager, "secret.zip")

                self.assertTrue(self._trigger_menu(window, [link]))
                self._drain(manager)
                self.assertIn(EXTRACTION_FAILED, link.error)
                self.assertFalse(
                    (root / "out" / "secret" / "payload.txt").exists())

                manager.settings.extract_passwords = ["wrong", "secret"]
                self.assertTrue(self._trigger_menu(window, [link]))
                self._drain(manager)

                self.assertTrue(link.meta.get("extracted"))
                self.assertEqual(link.error, "")
                self.assertEqual(
                    (root / "out" / "secret" / "payload.txt").read_text(),
                    "secret payload")

    def test_menu_disables_a_preexisting_target_and_keeps_traversal_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _zip(root / "keep.zip")
            with zipfile.ZipFile(root / "evil.zip", "w") as handle:
                handle.writestr("../escape.txt", "payload")
            target = root / "out" / "keep"
            target.mkdir(parents=True)
            (target / "keep.txt").write_text("keep me")
            with self._window(root, root / "config",
                              extract_target_dir=str(root / "out")) as (window, manager):
                keep = self._finish(window, manager, "keep.zip")
                evil = self._finish(window, manager, "evil.zip")

                self.assertFalse(self._trigger_menu(window, [keep]))
                self.assertEqual(manager.extract_now([keep.uid]), 0)
                self.assertEqual(keep.state, State.FINISHED)
                self.assertNotIn(EXTRACTION_FAILED, keep.error)
                self.assertIsNone(keep.meta.get("extracted"))
                self.assertEqual((target / "keep.txt").read_text(), "keep me")
                self.assertFalse((target / "payload.txt").exists())

                # Direct extraction still refuses safely; only the menu is
                # kept from offering an action that is guaranteed to fail.
                ok, message = extract_archive(
                    root / "keep.zip", target_dir=root / "out")
                self.assertFalse(ok)
                self.assertIn("already exists", message)

                self.assertTrue(self._trigger_menu(window, [evil]))
                self._drain(manager)
                self.assertIn(EXTRACTION_FAILED, evil.error)
                self.assertIn("unsafe path", evil.error)
                self.assertFalse((root / "escape.txt").exists())

    @unittest.skipUnless(rar_tool_installed(),
                         "a RAR-capable tool is required for the live set")
    def test_menu_extracts_a_real_set_from_volume_one_and_locks_every_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for part in (1, 2, 3):
                name = f"rar3-vols.part{part}.rar"
                (root / name).write_bytes((DATA_DIR / name).read_bytes())
            with self._window(root, root / "config",
                              extract_target_dir=str(root / "out")) as (window, manager):
                links = [self._finish(window, manager,
                                      f"rar3-vols.part{part}.rar")
                         for part in (1, 2, 3)]
                seen: list[str] = []
                real_extract = manager_module.extract_archive

                def spy(path, **kwargs):
                    seen.append(Path(path).name)
                    return real_extract(path, **kwargs)

                with mock.patch("jdlite.manager.extract_archive", side_effect=spy):
                    self.assertTrue(self._trigger_menu(window, [links[2]]))
                    self._drain(manager)

                self.assertEqual(seen, ["rar3-vols.part1.rar"])
                self.assertTrue(all(link.meta.get("extracted") for link in links))
                self.assertFalse(any(link.extraction_failed for link in links))
                self.assertTrue(
                    (root / "out" / "rar3-vols" / "vols" / "bigfile.txt").is_file())
                self.assertFalse(self._trigger_menu(window, [links[1]]))
                self.assertFalse(self._trigger_menu(window, [links[2]]))
                self.assertEqual(manager.extract_now([links[2].uid]), 0)

    @unittest.skipUnless(rar_tool_installed(),
                         "a RAR-capable tool is required for the live set")
    def test_menu_accepts_an_old_style_rar_volume_and_starts_from_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = {1: "show.rar", 2: "show.r00", 3: "show.r01"}
            for part, name in names.items():
                (root / name).write_bytes(
                    (DATA_DIR / f"rar3-vols.part{part}.rar").read_bytes())
            with self._window(root, root / "config",
                              extract_target_dir=str(root / "out")) as (window, manager):
                links = [self._finish(window, manager, names[part])
                         for part in (1, 2, 3)]
                seen: list[str] = []
                real_extract = manager_module.extract_archive

                def spy(path, **kwargs):
                    seen.append(Path(path).name)
                    return real_extract(path, **kwargs)

                with mock.patch("jdlite.manager.extract_archive", side_effect=spy):
                    self.assertTrue(self._trigger_menu(window, [links[1]]))
                    self._drain(manager)

                self.assertEqual(seen, ["show.rar"])
                self.assertTrue(all(link.meta.get("extracted") for link in links))
                self.assertFalse(any(link.extraction_failed for link in links))
                self.assertTrue(
                    (root / "out" / "show" / "vols" / "bigfile.txt").is_file())
                self.assertFalse(self._trigger_menu(window, [links[1]]))
                self.assertFalse(self._trigger_menu(window, [links[2]]))
                self.assertEqual(manager.extract_now([links[1].uid]), 0)

    @unittest.skipUnless(rar_tool_installed(),
                         "a RAR-capable tool is required for the live set")
    def test_menu_recognizes_a_legacy_downloads_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config"
            config.mkdir()
            for part in (1, 2, 3):
                name = f"rar3-vols.part{part}.rar"
                (root / name).write_bytes((DATA_DIR / name).read_bytes())
            target = root / "out" / "rar3-vols"
            target.mkdir(parents=True)
            (target / "vols").mkdir()
            (target / "vols" / "bigfile.txt").write_text("extracted earlier")

            # Seed a downloads.json where only volume 1 carries the extracted
            # marker, then let the real window load that persisted state.
            settings = Settings(download_dir=str(root))
            settings.auto_extract = False
            with mock.patch("jdlite.manager.config_dir", return_value=config):
                seed = DownloadManager(settings, AccountStore(root / "accounts.json"),
                                       StatsTracker())
                package = seed.add_package("UI")
                carried = []
                for part in (1, 2, 3):
                    name = f"rar3-vols.part{part}.rar"
                    path = root / name
                    link = seed.add_link(package,
                                         url=f"http://example.invalid/{name}",
                                         name=name, size=path.stat().st_size)
                    self.assertIsNotNone(link)
                    link.path = str(path)
                    link.state = State.FINISHED
                    carried.append(link)
                carried[0].meta["extracted"] = True
                seed.save()
                seed.shutdown()

            with self._window(root, config,
                              extract_target_dir=str(root / "out")) as (window, manager):
                links = {link.name: link for _package, link in manager.iter_links()}
                first = links["rar3-vols.part1.rar"]
                second = links["rar3-vols.part2.rar"]
                self.assertTrue(first.meta.get("extracted"))
                self.assertIsNone(second.meta.get("extracted"))
                self.assertEqual(second.state, State.FINISHED)

                self.assertFalse(self._trigger_menu(window, [second]))
                self.assertEqual(manager.extract_now([second.uid]), 0)
                self.assertFalse(
                    any(link.extraction_failed for link in links.values()))

                shutil.rmtree(target)
                self.assertTrue(self._trigger_menu(window, [second]))
                self._drain(manager)
                self.assertTrue(
                    all(link.meta.get("extracted") for link in links.values()))
                self.assertFalse(
                    any(link.extraction_failed for link in links.values()))
                self.assertTrue(
                    (target / "vols" / "bigfile.txt").is_file())


    def test_menu_rejects_a_set_with_a_failed_first_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for part in (1, 2, 3):
                (root / f"show.part{part}.rar").write_bytes(b"volume")
            with self._window(root, root / "config",
                              extract_target_dir=str(root / "out")) as (window, manager):
                links = [self._finish(window, manager, f"show.part{part}.rar")
                         for part in (1, 2, 3)]
                links[0].state = State.FAILED
                links[0].error = "HTTP 404"
                window.tree.rebuild()

                self.assertFalse(self._trigger_menu(window, [links[1]]))
                self.assertEqual(manager.extract_now([links[1].uid]), 0)
                self.assertFalse((root / "out").exists())
                self.assertEqual(links[1].state, State.FINISHED)
                self.assertFalse(links[1].meta.get("extracted"))

    def test_menu_rejects_a_set_without_its_first_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for part in (2, 3):
                (root / f"show.part{part}.rar").write_bytes(b"volume")
            with self._window(root, root / "config",
                              extract_target_dir=str(root / "out")) as (window, manager):
                links = [self._finish(window, manager, f"show.part{part}.rar")
                         for part in (2, 3)]

                self.assertFalse(self._trigger_menu(window, [links[0]]))
                self.assertFalse(self._trigger_menu(window, [links[1]]))
                self.assertEqual(manager.extract_now([links[0].uid]), 0)
                self.assertEqual(manager.extract_now([links[1].uid]), 0)
                self.assertFalse((root / "out").exists())
                self.assertFalse(any(link.meta.get("extracted") for link in links))


class SettingsExtractionFieldsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_target_and_password_fields_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(download_dir=tmp)
            dialog = SettingsDialog(settings, {})
            dialog.extract_target_dir.setText(str(Path(tmp) / "out"))
            dialog.extract_passwords.setPlainText("first\nsecond")
            dialog.accept()
            self.assertEqual(dialog.updated.extract_target_dir, str(Path(tmp) / "out"))
            self.assertEqual(dialog.updated.extract_passwords, ["first", "second"])


if __name__ == "__main__":
    unittest.main()
