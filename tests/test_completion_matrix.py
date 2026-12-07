"""Independent completion-boundary matrix using real HttpJobs and a local server.

The six instants are gated in the actual transfer/finalisation pipeline:

* after_bytes       -- the transfer method returned; run() has not resumed
* before_finalise   -- bytes are complete, _finalise has not been entered
* before_rename     -- bytes are in the .part file, os.replace has not run
* after_publish     -- the output exists and the result is published, _finalise
                       has not returned to _run_job
* before_done_queue -- _run_job has the result, but the done event is blocked
* done_queued       -- the done event is in the manager queue, not yet drained

Every instant is combined with per-link/global pause and stop and with plain,
auto-extract-keep and auto-extract-delete paths; pre-existing destinations add
collision variants that force the unique `name (1).ext` publish path.
"""
from __future__ import annotations

import io
import os
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

# Isolate every XDG path before the application modules resolve them.
_TMP = Path(tempfile.mkdtemp(prefix="jdlite-matrix-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from jdlite import engine_http  # noqa: E402
from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.engine_http import HttpJob  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.net import unique_path  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402

from server import LocalServer  # noqa: E402

PAYLOAD = bytes(range(256)) * 64 + b"completion-matrix"
ARCHIVE_NAME = "archive.zip"
EXTRACTED_NAME = "archive/hello.txt"


class _QueueGate:
    """A queue proxy that gates or signals a done event produced by _run_job."""

    def __init__(self, inner, *, gate: threading.Event | None = None,
                 entered: threading.Event | None = None,
                 queued: threading.Event | None = None) -> None:
        self.inner = inner
        self.gate = gate
        self.entered = entered
        self.queued = queued

    def put(self, item, *args, **kwargs) -> None:
        if item and item[0] == "done" and self.gate is not None:
            if self.entered is not None:
                self.entered.set()
            self.gate.wait(30)
        self.inner.put(item, *args, **kwargs)
        if item and item[0] == "done" and self.queued is not None:
            self.queued.set()

    def __getattr__(self, name):
        return getattr(self.inner, name)


class CompletionBoundaryMatrixTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("hello.txt", b"extracted")
        cls.archive_payload = buffer.getvalue()

    @contextmanager
    def _gate_instant(self, manager: DownloadManager, instant: str,
                      dest: Path):
        gate = threading.Event()
        entered = threading.Event()
        if instant == "after_bytes":
            original_segments = HttpJob._download_segments
            original_stream = HttpJob._download_stream

            def gated_segments(job, size):
                original_segments(job, size)
                entered.set()
                gate.wait(30)

            def gated_stream(job, size):
                original_stream(job, size)
                entered.set()
                gate.wait(30)

            with (mock.patch.object(HttpJob, "_download_segments", gated_segments),
                  mock.patch.object(HttpJob, "_download_stream", gated_stream)):
                try:
                    yield gate, entered
                finally:
                    gate.set()
        elif instant == "before_finalise":
            original_finalise = HttpJob._finalise

            def gated_entry(job, expected):
                entered.set()
                gate.wait(30)
                return original_finalise(job, expected)

            with mock.patch.object(HttpJob, "_finalise", gated_entry):
                try:
                    yield gate, entered
                finally:
                    gate.set()
        elif instant == "before_rename":
            original_replace = engine_http.os.replace

            def gated_replace(src, dst, *args, **kwargs):
                if Path(dst) == dest:
                    entered.set()
                    gate.wait(30)
                return original_replace(src, dst, *args, **kwargs)

            with mock.patch.object(engine_http.os, "replace", gated_replace):
                try:
                    yield gate, entered
                finally:
                    gate.set()
        elif instant == "after_publish":
            original_finalise = HttpJob._finalise

            def gated_finalise(job, expected):
                result = original_finalise(job, expected)
                entered.set()
                gate.wait(30)
                return result

            with mock.patch.object(HttpJob, "_finalise", gated_finalise):
                try:
                    yield gate, entered
                finally:
                    gate.set()
        elif instant == "before_done_queue":
            inner = manager._events
            manager._events = _QueueGate(inner, gate=gate, entered=entered)
            try:
                yield gate, entered
            finally:
                gate.set()
                manager._events = inner
        elif instant == "done_queued":
            inner = manager._events
            manager._events = _QueueGate(inner, queued=entered)
            try:
                yield None, entered
            finally:
                manager._events = inner
        else:  # pragma: no cover - test bug
            raise AssertionError(f"unknown instant {instant}")

    def _manager(self, tmp: str, *, archive: bool, delete: bool) -> DownloadManager:
        settings = Settings(download_dir=tmp)
        settings.max_concurrent = 1
        settings.chunks_per_file = 2
        settings.auto_extract = archive
        settings.extract_delete_archive = delete
        settings.extract_subfolder = True
        return DownloadManager(settings,
                               AccountStore(Path(tmp) / "accounts.json"),
                               StatsTracker())

    @staticmethod
    def _act(manager: DownloadManager, action: str, uid: str) -> None:
        if action == "pause_link":
            manager.pause_links([uid])
        elif action == "stop_link":
            manager.stop_links([uid])
        elif action == "pause_all":
            manager.pause_all()
        elif action == "stop_all":
            manager.stop_all()
        else:  # pragma: no cover - test bug
            raise AssertionError(f"unknown action {action}")

    def _assert_not_demoted(self, link, where: str) -> None:
        self.assertNotIn(
            link.state,
            (State.PAUSED, State.QUEUED, State.UNVERIFIED),
            f"{where}: link was demoted to {link.state}",
        )

    def _advance_to_finished(self, manager: DownloadManager, link) -> None:
        deadline = time.time() + 20
        while time.time() < deadline:
            manager.tick()
            self._assert_not_demoted(link, "after tick")
            thread = manager._threads.get(link.uid)
            job_done = thread is None or not thread.is_alive()
            if (link.state == State.FINISHED and job_done
                    and link.uid not in manager._jobs
                    and link.uid not in manager._results):
                for extraction in list(manager._archive_pool):
                    extraction.join(timeout=10)
                manager.tick()
                if (link.state == State.FINISHED
                        and manager._threads.get(link.uid) is None
                        and link.uid not in manager._jobs
                        and link.uid not in manager._results):
                    break
            time.sleep(0.01)

        # Drain thread_end/extracted events even when Finished was already set.
        manager.tick()
        for thread in list(manager._archive_pool):
            thread.join(timeout=10)
        manager.tick()
        self.assertEqual(link.state, State.FINISHED, link.error)
        self.assertNotIn(link.state, (State.PAUSED, State.QUEUED, State.UNVERIFIED))
        self.assertIsNone(manager._threads.get(link.uid),
                          "the job thread was still alive at final assertion")
        self.assertNotIn(link.uid, manager._jobs,
                         "the job was still tracked at final assertion")
        self.assertNotIn(link.uid, manager._results,
                         "a late done result was not drained")

    def _files(self, tmp: str) -> list[str]:
        root = Path(tmp)
        return sorted(path.relative_to(root).as_posix()
                      for path in root.rglob("*") if path.is_file())

    def _assert_outputs(self, tmp: str, link, *, archive: bool, delete: bool,
                        collision: bool = False) -> None:
        files = self._files(tmp)
        allowed_unique = set()
        if collision and archive:
            allowed_unique = {"archive (1).zip", "archive (1)/hello.txt"}
        elif collision:
            allowed_unique = {"matrix (1).bin"}
        self.assertFalse([name for name in files
                          if ("(1)" in name and name not in allowed_unique)
                          or name.endswith(".part")
                          or name.endswith(".part.json")],
                         f"orphan/duplicate/temp file left behind: {files}")
        if collision and not archive:
            unique = Path(tmp) / "matrix (1).bin"
            self.assertEqual(files, ["matrix (1).bin", "matrix.bin"])
            self.assertEqual((Path(tmp) / "matrix.bin").read_bytes(),
                             b"X" * len(PAYLOAD))
            self.assertEqual(unique.read_bytes(), PAYLOAD)
            self.assertEqual(Path(link.path), unique)
            return
        if collision and archive:
            stale = Path(tmp) / ARCHIVE_NAME
            unique = Path(tmp) / "archive (1).zip"
            extracted = Path(tmp) / "archive (1)" / "hello.txt"
            self.assertEqual(stale.read_bytes(), b"X" * len(self.archive_payload))
            self.assertEqual(extracted.read_bytes(), b"extracted")
            if delete:
                self.assertEqual(files, ["archive (1)/hello.txt", "archive.zip"])
                self.assertFalse(unique.exists(),
                                 "the unique archive should be deleted")
                self.assertEqual(Path(link.path), Path(tmp) / "archive (1)")
            else:
                self.assertEqual(files, sorted(["archive (1).zip", "archive.zip",
                                                "archive (1)/hello.txt"]))
                self.assertEqual(unique.read_bytes(), self.archive_payload)
                self.assertEqual(Path(link.path), unique)
            return
        if archive:
            if delete:
                self.assertEqual(files, [EXTRACTED_NAME])
                self.assertFalse((Path(tmp) / ARCHIVE_NAME).exists(),
                                 "archive should be deleted after extraction")
                self.assertTrue(Path(link.path).is_dir())
            else:
                self.assertEqual(files, sorted([ARCHIVE_NAME, EXTRACTED_NAME]))
                self.assertEqual((Path(tmp) / ARCHIVE_NAME).read_bytes(),
                                 self.archive_payload)
            self.assertTrue((Path(tmp) / EXTRACTED_NAME).is_file())
            self.assertEqual((Path(tmp) / EXTRACTED_NAME).read_bytes(), b"extracted")
        else:
            self.assertEqual(files, ["matrix.bin"])
            self.assertEqual((Path(tmp) / "matrix.bin").read_bytes(), PAYLOAD)
            self.assertEqual(Path(link.path), Path(tmp) / "matrix.bin")

    def _start_again(self, manager: DownloadManager, link, server: LocalServer,
                     tmp: str, *, archive: bool, delete: bool,
                     collision: bool = False) -> None:
        files = self._files(tmp)
        served = server.served()
        manager.start_links([link.uid])
        for _ in range(5):
            manager.tick()
            self._assert_not_demoted(link, "per-link Start")
            time.sleep(0.01)
        self.assertEqual(link.state, State.FINISHED)
        manager.start_all()
        for _ in range(5):
            manager.tick()
            self._assert_not_demoted(link, "global Start")
            time.sleep(0.01)
        self.assertEqual(link.state, State.FINISHED)
        self.assertEqual(server.served(), served,
                         "Start issued a new network request")
        self.assertEqual(self._files(tmp), files, "Start changed the output files")
        self._assert_outputs(tmp, link, archive=archive, delete=delete,
                             collision=collision)

    def test_late_events_cannot_revive_a_finished_link(self):
        from jdlite.manager import DownloadManager

        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp):
            with mock.patch("jdlite.manager.config_dir",
                            return_value=Path(config_tmp) / "config"):
                manager = self._manager(tmp, archive=False, delete=False)
                try:
                    package = manager.add_package("LateEvents")
                    link = manager.add_link(package, url="http://example.invalid/done.bin",
                                            name="done.bin", size=len(PAYLOAD))
                    dest = Path(tmp) / "done.bin"
                    dest.write_bytes(PAYLOAD)
                    link.path = str(dest)
                    link.state = State.FINISHED
                    link.downloaded = len(PAYLOAD)
                    for event in (
                        ("progress", link.uid,
                         {"downloaded": 1, "size": len(PAYLOAD), "speed": 1.0}),
                        ("meta", link.uid, {"size": 1}),
                        ("stopped", link.uid, True),
                        ("cancelled", link.uid),
                        ("failed", link.uid, "late failure"),
                    ):
                        manager._events.put(event)
                    manager.tick()
                    self.assertEqual(link.state, State.FINISHED)
                    self.assertEqual(link.path, str(dest))
                    self.assertEqual(link.downloaded, len(PAYLOAD))
                finally:
                    manager.shutdown()

    def test_real_http_boundary_matrix(self):
        instants = ("after_bytes", "before_finalise", "before_rename",
                    "after_publish", "before_done_queue", "done_queued")
        actions = ("pause_link", "stop_link", "pause_all", "stop_all")
        cases = [(False, False), (True, False), (True, True)]

        for instant in instants:
            for action in actions:
                for archive, delete in cases:
                    with self.subTest(instant=instant, action=action,
                                      archive=archive, delete=delete):
                        self._run_case(instant, action, archive=archive,
                                       delete=delete)
                # The same finalisation boundary with a real pre-existing
                # file, which forces the unique "name (1).ext" publish path.
                with self.subTest(instant=instant, action=action, collision=True):
                    self._run_case(instant, action, archive=False, delete=False,
                                   collision=True)
                for archive, delete in ((True, False), (True, True)):
                    with self.subTest(instant=instant, action=action,
                                      archive=archive, delete=delete,
                                      collision=True):
                        self._run_case(instant, action, archive=archive,
                                       delete=delete, collision=True)

        # The single-stream transfer path publishes the same completion state.
        for action in actions:
            with self.subTest(instant="after_bytes", action=action, stream=True):
                self._run_case("after_bytes", action, archive=False, delete=False,
                               support_ranges=False)

    def _run_case(self, instant: str, action: str, *, archive: bool,
                  delete: bool, collision: bool = False,
                  support_ranges: bool = True) -> None:
        payload = self.archive_payload if archive else PAYLOAD
        name = ARCHIVE_NAME if archive else "matrix.bin"
        with (tempfile.TemporaryDirectory() as config_tmp,
              tempfile.TemporaryDirectory() as tmp,
              LocalServer(payload, support_ranges=support_ranges) as server):
            # A fresh queue store per case: otherwise a finished link from a
            # previous case is loaded and scheduled before this link.
            with mock.patch("jdlite.manager.config_dir",
                            return_value=Path(config_tmp) / "config"):
                manager = self._manager(tmp, archive=archive, delete=delete)
                try:
                    self._run_case_body(manager, instant, action, archive=archive,
                                        delete=delete, collision=collision,
                                        tmp=tmp, server=server, payload=payload,
                                        name=name)
                finally:
                    manager.shutdown()

    def _run_case_body(self, manager, instant, action, *, archive, delete,
                       collision, tmp, server, payload, name) -> None:
        package = manager.add_package("BoundaryMatrix")
        link = manager.add_link(package, url=server.url("/" + name),
                                name=name, size=len(payload))
        self.assertIsNotNone(link)
        dest = Path(tmp) / name
        link.path = str(dest)
        extraction_calls = 0
        original_extraction = manager._start_extraction

        def counted_extraction(link_arg):
            nonlocal extraction_calls
            extraction_calls += 1
            return original_extraction(link_arg)

        manager._start_extraction = counted_extraction
        if collision:
            dest.write_bytes(b"X" * len(payload))
            manager.start_all()
            manager.tick()
            self.assertEqual(link.state, State.UNVERIFIED)
            manager.start_all()
            gate_dest = Path(unique_path(dest))
        else:
            manager.start_all()
            gate_dest = dest

        with self._gate_instant(manager, instant, gate_dest) as (release, entered):
            manager.tick()
            self.assertTrue(entered.wait(20),
                            f"{instant}: job never reached the gate")
            self._assert_not_demoted(link, f"{instant} before action")
            if instant in ("after_bytes", "before_finalise", "before_rename"):
                self.assertFalse(gate_dest.exists(),
                                 "the gate fired after the rename")
            elif instant == "after_publish":
                self.assertTrue(gate_dest.exists(),
                                "the gate fired before the publish")
                self.assertFalse(Path(str(gate_dest) + ".part").exists(),
                                 "a part file survived publish")
            elif instant in ("before_done_queue", "done_queued"):
                self.assertIn(link.uid, manager._results,
                              "the manager never observed the result")
                self.assertEqual(link.state, State.ACTIVE,
                                 "the done event was drained too early")

            self._act(manager, action, link.uid)
            self._assert_not_demoted(link, f"{instant}/{action} immediately")
            if release is not None:
                release.set()

            self._advance_to_finished(manager, link)
            self._assert_outputs(tmp, link, archive=archive, delete=delete,
                                 collision=collision)
            self.assertEqual(manager.stats.session.files, 1,
                             "one finished link was counted more than once")
            self.assertEqual(extraction_calls, 1 if archive else 0,
                             "finalisation/extraction was applied more than once")
            self._start_again(manager, link, server, tmp, archive=archive,
                              delete=delete, collision=collision)
