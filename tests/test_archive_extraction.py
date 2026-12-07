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
from pathlib import Path
from unittest import mock

from PyQt6.QtWidgets import QApplication

from jdlite.accounts import AccountStore
from jdlite.archive import extract_archive
from jdlite.config import Settings
from jdlite.manager import DownloadManager
from jdlite.models import EXTRACTION_FAILED, State
from jdlite.stats import StatsTracker
from jdlite.ui.settings_dialog import SettingsDialog

DATA_DIR = Path(__file__).with_name("data")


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
