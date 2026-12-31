"""Headless agent API, local socket protocol, CLI and failure log integration."""
from __future__ import annotations

import copy
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

_TMP = Path(tempfile.mkdtemp(prefix="jdlite-agent-api-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QDialog  # noqa: E402

from jdlite.agent_api import (  # noqa: E402
    AgentAPI,
    AgentError,
    AgentLock,
    AgentServer,
    agent_daemon_running,
    agent_lock_held,
    agent_socket_path,
    rpc_call,
)
from jdlite.agent_cli import _create_headless_window, agent_main  # noqa: E402
from jdlite.agent_log import AgentLog  # noqa: E402
from jdlite.config import APP_VERSION, Settings, load_settings, save_settings  # noqa: E402
from jdlite.extractor import Analyzer  # noqa: E402
from jdlite.models import State  # noqa: E402

from server import LocalServer  # noqa: E402


class _FakeAPI:
    """Minimal API double for socket tests that must not use Qt timers."""

    def __init__(self, log: AgentLog) -> None:
        self.agent_log = log

    def pump(self, seconds: float = 0.0) -> None:
        pass

    def dispatch(self, method: str, params: dict) -> dict:
        if method == "ping":
            return {"ok": True, "pid": 4242}
        if method == "shutdown":
            return {"stopping": True}
        if method == "boom":
            raise AgentError("test_error", "boom")
        raise AgentError("unknown_method", f"Unknown method: {method}")


def _raw_request(sock_path: Path, payload: bytes) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5.0)
        conn.connect(str(sock_path))
        conn.sendall(payload)
        conn.shutdown(socket.SHUT_WR)
        data = b""
        while b"\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.split(b"\n", 1)[0].decode("utf-8"))


class AgentAPITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jdlite-agent-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        patcher = mock.patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.tmp / "config"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "XDG_DATA_HOME": str(self.tmp / "data"),
            "XDG_RUNTIME_DIR": str(self.tmp / "run"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def _api(self, **overrides) -> tuple[AgentAPI, AgentLog]:
        settings = Settings(
            download_dir=str(self.tmp / "downloads"),
            notify=False,
            clipboard_monitor=False,
            timeout=10,
            retries=0,
            max_concurrent=2,
            chunks_per_file=2,
        )
        for key, value in overrides.items():
            setattr(settings, key, value)
        log = AgentLog(self.tmp / "agent-log.jsonl")
        api = AgentAPI(settings=settings, agent_log=log)
        self.addCleanup(api.close)
        return api, log

    # ------------------------------------------------------------------ basics
    def test_method_catalog_lists_every_dispatchable_method(self):
        api, _log = self._api()
        catalog = api.dispatch("methods")
        methods = catalog["methods"]
        aliases = catalog["aliases"]
        expected = {
            "ping", "status", "methods", "grab", "wait", "grabber_list",
            "move_to_downloads", "remove_grabbed", "clear_grabber",
            "downloads_list", "change_download_location", "start", "pause",
            "stop", "force_start",
            "remove_downloads", "remove_finished", "clean_errors", "challenges",
            "resume_challenge", "resume_password", "skip_challenge",
            "config_get", "config_set", "log_report", "log_query", "log_clear",
            "show_window", "shutdown",
        }
        self.assertEqual(set(methods), expected)
        for name, spec in methods.items():
            self.assertTrue(spec["summary"], name)
            self.assertIsInstance(spec["params"], dict, name)
        for alias, canonical in aliases.items():
            self.assertIn(canonical, methods)
        self.assertEqual(aliases["add_urls"], "grab")
        self.assertEqual(aliases["report_failure"], "log_report")
        self.assertEqual(aliases["list_downloads"], "downloads_list")
        self.assertEqual(aliases["change_location"],
                         "change_download_location")
        self.assertIn("folder", methods["change_download_location"]["params"])
        self.assertTrue(
            methods["change_download_location"]["params"]["uids"]["required"])
        self.assertIn("max_concurrent", methods["config_set"]["params"])
        challenge_params = methods["resume_challenge"]["params"]
        self.assertIn("session", challenge_params)
        self.assertNotIn("required", challenge_params["input"])
        self.assertEqual(api.dispatch("ping")["version"], APP_VERSION)
        self.assertTrue(api.dispatch("ping")["ok"])

    def test_socket_path_defaults(self):
        uid = os.getuid()
        with mock.patch.dict(os.environ, {
            "XDG_RUNTIME_DIR": "/run/user/1234",
            "XDG_CONFIG_HOME": "/tmp/other-config",
        }, clear=True):
            self.assertEqual(agent_socket_path(),
                             Path("/run/user/1234") / f"jdlite-agent-{uid}.sock")
        with mock.patch.dict(os.environ, {
            "XDG_RUNTIME_DIR": "",
            "XDG_CONFIG_HOME": "/tmp/agent-config",
        }, clear=True):
            self.assertEqual(agent_socket_path(),
                             Path("/tmp/agent-config/jdlite/agent.sock"))

    # ------------------------------------------------------------------ workflow
    def test_grab_move_download_list_and_remove(self):
        api, _log = self._api()
        payload = b"agent-api-payload-" * 1500
        with LocalServer(payload) as server:
            result = api.dispatch("add_urls", {"urls": [server.url("/file.bin")]})
            self.assertEqual(result["queued"], 1)
            self.assertTrue(result["grabber_busy"])

            waited = api.dispatch("wait", {"target": "grab", "timeout": 15})
            self.assertTrue(waited["reached"], waited)
            self.assertEqual(waited["target"], "grabber")
            self.assertEqual(waited["status"]["grabbed_links"], 1)

            listing = api.dispatch("list_grabber")
            self.assertEqual(listing["count"], 1)
            self.assertFalse(listing["truncated"])
            self.assertFalse(listing["busy"])
            package = listing["packages"][0]
            link = package["links"][0]
            self.assertEqual(link["name"], "file.bin")
            self.assertEqual(link["availability"], "online")
            self.assertEqual(link["engine"], "http")
            self.assertEqual(link["url"], server.url("/file.bin"))
            self.assertFalse(link["filtered"])
            self.assertNotIn("meta", link)

            moved = api.dispatch("move", {"start": True})
            self.assertEqual(moved["moved"], 1)
            self.assertEqual(moved["added"], 1)
            self.assertTrue(moved["started"])
            self.assertEqual(len(moved["uids"]), 1)
            self.assertEqual(moved["status"]["grabbed_links"], 0)
            uid = moved["uids"][0]

            done = api.dispatch("wait", {"target": "downloads", "timeout": 30})
            self.assertTrue(done["reached"], done)
            self.assertEqual(done["status"]["counts"]["finished"], 1)
            self.assertEqual(done["status"]["pending"], 0)

            downloads = api.dispatch("list_downloads", {"state": "finished"})
            self.assertEqual(downloads["count"], 1)
            self.assertEqual(downloads["returned"], 1)
            self.assertFalse(downloads["truncated"])
            item = downloads["packages"][0]["links"][0]
            self.assertEqual(item["uid"], uid)
            self.assertEqual(item["state"], State.FINISHED)
            self.assertEqual(item["state_label"], "Finished")
            self.assertEqual(item["size"], len(payload))
            self.assertEqual(item["error"], "")
            self.assertEqual(item["progress"], 1.0)
            self.assertEqual(item["remaining"], 0)
            path = Path(item["path"])
            self.assertEqual(path.read_bytes(), payload)

            status = api.dispatch("status")
            self.assertEqual(status["links"], 1)
            self.assertEqual(status["packages"], 1)
            self.assertEqual(status["pending"], 0)
            self.assertEqual(status["active"], 0)
            self.assertEqual(status["counts"]["finished"], 1)
            self.assertEqual(status["counts"]["failed"], 0)
            self.assertEqual(status["grabbed_links"], 0)
            self.assertEqual(status["challenges"], 0)
            self.assertEqual(status["download_dir"],
                             str(self.tmp / "downloads"))
            self.assertTrue(status["log_path"].endswith("agent-log.jsonl"))

            removed = api.dispatch("remove_downloads", {
                "uids": [uid], "delete_files": True})
            self.assertEqual(removed["removed"], 1)
            self.assertEqual(removed["status"]["links"], 0)
            self.assertFalse(path.exists())

    def test_staged_move_then_global_start_and_filter_override(self):
        api, _log = self._api()
        payload = b"filtered-payload-" * 512
        with LocalServer(payload) as server:
            api.dispatch("grab", {"urls": [server.url("/file.bin")]})
            self.assertTrue(api.dispatch(
                "wait", {"target": "grabber", "timeout": 15})["reached"])
            item = api.dispatch("grabber_list")["packages"][0]["links"][0]
            uid = item["uid"]
            self.assertFalse(item["filtered"])

            api.settings.grabber_filters = [{
                "enabled": True, "pattern": "file.bin", "regex": False,
            }]
            filtered = api.dispatch("grabber_list")["packages"][0]["links"][0]
            self.assertTrue(filtered["filtered"])

            with self.assertRaises(AgentError) as caught:
                api.dispatch("move_to_downloads", {"uids": [uid]})
            self.assertEqual(caught.exception.code, "filtered")
            self.assertEqual(caught.exception.details, {"uids": [uid]})
            self.assertEqual(api.manager.packages, [])

            skipped = api.dispatch("move_to_downloads")
            self.assertEqual(skipped["moved"], 0)
            self.assertEqual(skipped["added"], 0)
            self.assertEqual(skipped["skipped_filtered"], 1)
            self.assertFalse(skipped["started"])
            self.assertEqual(api.dispatch("grabber_list")["count"], 1)

            moved = api.dispatch("move_to_downloads", {
                "uids": [uid], "include_filtered": True, "start": False,
            })
            self.assertEqual(moved["moved"], 1)
            self.assertEqual(moved["added"], 1)
            self.assertFalse(moved["started"])
            self.assertEqual(moved["status"]["counts"]["paused"], 1)
            new_uid = moved["uids"][0]
            self.assertEqual(api.manager.lookup(new_uid)[1].state, State.PAUSED)
            self.assertEqual(api.dispatch("grabber_list")["count"], 0)

            started = api.dispatch("start")
            self.assertEqual(started["action"], "start")
            self.assertTrue(started["all"])
            self.assertTrue(started["status"]["running"])
            done = api.dispatch("wait", {"target": "downloads", "timeout": 30})
            self.assertTrue(done["reached"], done)
            self.assertEqual(done["status"]["counts"]["finished"], 1)
            path = Path(api.manager.lookup(new_uid)[1].path)
            self.assertEqual(path.read_bytes(), payload)
            api.dispatch("remove_downloads", {"uids": [new_uid],
                                             "delete_files": True})

    def test_failed_download_is_logged_and_force_start_retries(self):
        api, log = self._api()
        with LocalServer(b"x" * 2048) as server:
            api.dispatch("grab", {"urls": [server.url("/missing")]})
            self.assertTrue(api.dispatch(
                "wait", {"target": "grabber", "timeout": 15})["reached"])
            moved = api.dispatch("move_to_downloads", {"start": True})
            self.assertEqual(moved["added"], 1)
            uid = moved["uids"][0]
            done = api.dispatch("wait", {"target": "downloads", "timeout": 20})
            self.assertTrue(done["reached"], done)
            self.assertEqual(done["status"]["counts"]["failed"], 1)

            listing = api.dispatch("downloads_list", {"state": "failed"})
            self.assertEqual(listing["count"], 1)
            item = listing["packages"][0]["links"][0]
            self.assertEqual(item["uid"], uid)
            self.assertIn("HTTP 404", item["error"])
            self.assertEqual(item["state"], State.FAILED)

            failures = log.query(level="error", code="download_failed")
            self.assertEqual(len(failures), 1)
            record = failures[0]
            self.assertEqual(record["origin"], "app")
            self.assertEqual(record["tool"], "")
            self.assertEqual(record["plugin"], "")
            self.assertEqual(record["link_uid"], uid)
            self.assertIn("HTTP 404", record["message"])
            self.assertEqual(record["details"]["name"], "missing")
            self.assertEqual(record["details"]["attempts"], 1)
            self.assertEqual(record["details"]["engine"], "http")

            retried = api.dispatch("force_start", {"uids": [uid]})
            self.assertEqual(retried["action"], "force_start")
            self.assertEqual(retried["affected"], 1)
            done_again = api.dispatch(
                "wait", {"target": "downloads", "timeout": 20})
            self.assertTrue(done_again["reached"], done_again)
            self.assertEqual(done_again["status"]["counts"]["failed"], 1)
            failures = log.query(level="error", code="download_failed")
            self.assertEqual(len(failures), 2)
            self.assertEqual(failures[-1]["link_uid"], uid)
            # A deliberate force start restores the full retry budget.
            self.assertEqual(failures[-1]["details"]["attempts"], 1)

            cleaned = api.dispatch("clean_errors")
            self.assertEqual(cleaned["failed_links"], 1)
            self.assertEqual(cleaned["status"]["links"], 0)
            self.assertEqual(cleaned["status"]["counts"]["failed"], 0)

    def test_stop_with_uids_does_not_retry_the_link(self):
        from jdlite.engines import JobError, JobStopped

        api, _log = self._api()
        started: list[object] = []

        class FakeJob:
            def __init__(self, url, options, **kwargs):
                self.emit = kwargs.get("emit")
                self.stop = threading.Event()
                self.pause_intent = False
                self.cancelled = threading.Event()
                self.completed = None
                self.finalising = False

            def request_stop(self, pause=False):
                self.pause_intent = pause
                self.stop.set()

            def request_cancel(self):
                self.cancelled.set()
                self.stop.set()

            def run(self):
                started.append(self)
                self.emit("progress", downloaded=4096, size=100000)
                if self.stop.wait(5):
                    raise JobStopped(self.pause_intent)
                raise JobError("Ex-Load: You have to wait 23 hours")

        with mock.patch("jdlite.manager.HttpJob", FakeJob):
            package = api.manager.add_package("Stop")
            link = api.manager.add_link(
                package, url="https://ex-load.com/abcdefghijkl/x.rar.html",
                name="x.rar", size=100000, host="Ex-Load")
            link.meta["hoster"] = "exload"
            api.dispatch("start", {"uids": [link.uid]})
            deadline = time.time() + 5
            while time.time() < deadline and link.downloaded == 0:
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(link.state, State.ACTIVE)
            self.assertEqual(len(started), 1)

            stopped = api.dispatch("stop", {"uids": [link.uid]})
            self.assertEqual(stopped["affected"], 1)
            item = api.dispatch(
                "downloads_list", {"uids": [link.uid]}
            )["packages"][0]["links"][0]
            self.assertEqual(item["state"], State.QUEUED)
            self.assertEqual(item["error"], "")

            # Wait past the old retry delay and pump events: no new job may
            # start and no wait-limit error may replace the stopped state.
            deadline = time.time() + 0.8
            while time.time() < deadline:
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(len(started), 1)
            item = api.dispatch(
                "downloads_list", {"uids": [link.uid]}
            )["packages"][0]["links"][0]
            self.assertEqual(item["state"], State.QUEUED)
            self.assertEqual(item["error"], "")

            api.dispatch("start", {"uids": [link.uid]})
            deadline = time.time() + 5
            while time.time() < deadline and len(started) < 2:
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(len(started), 2)
            self.assertEqual(link.state, State.ACTIVE)

    def test_stop_all_holds_running_and_waiting_links(self):
        from jdlite.engines import JobError, JobStopped

        api, _log = self._api(max_concurrent=1, max_per_host=1)
        started: list[str] = []

        class FakeJob:
            def __init__(self, url, options, **kwargs):
                self.url = url
                self.emit = kwargs.get("emit")
                self.stop = threading.Event()
                self.pause_intent = False
                self.cancelled = threading.Event()
                self.completed = None
                self.finalising = False

            def request_stop(self, pause=False):
                self.pause_intent = pause
                self.stop.set()

            def request_cancel(self):
                self.cancelled.set()
                self.stop.set()

            def run(self):
                started.append(self.url)
                self.emit("progress", downloaded=4096, size=100000)
                if self.stop.wait(5):
                    raise JobStopped(self.pause_intent)
                raise JobError("timeout")

        with mock.patch("jdlite.manager.HttpJob", FakeJob):
            package = api.manager.add_package("StopAll")
            running = api.manager.add_link(
                package, url="https://example.test/running.bin",
                name="running.bin", size=100000, skip_duplicates=False)
            waiting = api.manager.add_link(
                package, url="https://example.test/waiting.bin",
                name="waiting.bin", size=100000, skip_duplicates=False)
            running_url, waiting_url = running.url, waiting.url
            api.dispatch("start")
            deadline = time.time() + 5
            while time.time() < deadline and (
                    started.count(running_url) < 1 or running.downloaded == 0):
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(started, [running_url])
            self.assertEqual(running.state, State.ACTIVE)
            self.assertEqual(waiting.state, State.QUEUED)

            stopped = api.dispatch("stop")
            self.assertTrue(stopped["all"])
            self.assertEqual(stopped["affected"], 2)
            items = api.dispatch("downloads_list")["packages"][0]["links"]
            by_uid = {item["uid"]: item for item in items}
            self.assertEqual(by_uid[running.uid]["state"], State.QUEUED)
            self.assertEqual(by_uid[running.uid]["error"], "")
            self.assertEqual(by_uid[waiting.uid]["state"], State.QUEUED)
            self.assertEqual(by_uid[waiting.uid]["error"], "")
            deadline = time.time() + 0.5
            while time.time() < deadline:
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(started, [running_url])

            api.dispatch("start", {"uids": [running.uid]})
            deadline = time.time() + 5
            while time.time() < deadline and not (
                    started.count(running_url) >= 2
                    and running.state == State.ACTIVE):
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(started.count(running_url), 2)
            self.assertEqual(started.count(waiting_url), 0)
            deadline = time.time() + 0.4
            while time.time() < deadline:
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(started.count(waiting_url), 0)
            self.assertEqual(waiting.state, State.QUEUED)
            self.assertEqual(waiting.error, "")

    def test_change_download_location_moves_partials_pins_and_skips(self):
        api, _log = self._api()
        package = api.manager.add_package("MoveLocation")
        link = api.manager.add_link(
            package, url="https://example.test/a.bin", name="a.bin",
            size=100, skip_duplicates=False)
        link.state = State.PAUSED
        old_path = Path(link.path)
        old_part = Path(str(old_path) + ".part")
        old_part.parent.mkdir(parents=True, exist_ok=True)
        old_part.write_bytes(b"partial")
        finished = api.manager.add_link(
            package, url="https://example.test/done.bin", name="done.bin",
            size=5, skip_duplicates=False)
        finished.state = State.FINISHED
        dest = self.tmp / "moved"
        dest.mkdir()
        (dest / "a.bin").write_bytes(b"existing")
        (dest / "a (1).bin.part").write_bytes(b"other partial")

        result = api.dispatch("change_download_location", {
            "uids": [link.uid, finished.uid], "folder": str(dest)})
        target = dest / "a (2).bin"
        self.assertEqual(result["moved"], 1)
        self.assertEqual(result["pending"], 0)
        self.assertEqual(result["unchanged"], 0)
        self.assertEqual(result["requested"], 2)
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["skipped"], [finished.uid])
        self.assertEqual(result["folder"], str(dest))
        self.assertEqual(Path(link.path), target)
        self.assertEqual(link.folder, str(dest))
        self.assertEqual(Path(str(target) + ".part").read_bytes(), b"partial")
        self.assertFalse(old_part.exists())
        self.assertEqual((dest / "a.bin").read_bytes(), b"existing")
        self.assertEqual((dest / "a (1).bin.part").read_bytes(),
                         b"other partial")
        item = api.dispatch("downloads_list", {"uids": [link.uid]}
                            )["packages"][0]["links"][0]
        self.assertEqual(item["path"], str(target))
        self.assertEqual(item["folder"], str(dest))

        # The alias works, and a global folder change keeps each pinned folder.
        other = api.manager.add_link(
            package, url="https://example.test/b.bin", name="b.bin",
            skip_duplicates=False)
        other.state = State.QUEUED
        alias_dest = self.tmp / "alias-dest"
        alias_dest.mkdir()
        alias_moved = api.dispatch("change_location", {
            "uids": [other.uid], "folder": str(alias_dest)})
        self.assertEqual(alias_moved["moved"], 1)
        self.assertEqual(Path(other.path), alias_dest / "b.bin")
        self.assertEqual(other.folder, str(alias_dest))
        again = api.dispatch("change_download_location", {
            "uids": [other.uid], "folder": str(alias_dest)})
        self.assertEqual(again["moved"], 0)
        self.assertEqual(again["unchanged"], 1)
        self.assertEqual(again["failed"], [])
        self.assertEqual(again["skipped"], [])
        self.assertEqual(other.folder, str(alias_dest))

        later = self.tmp / "later"
        api.dispatch("config_set", {"download_dir": str(later)})
        self.assertEqual(Path(link.path), target)
        self.assertEqual(link.folder, str(dest))
        self.assertEqual(Path(other.path), alias_dest / "b.bin")
        self.assertEqual(other.folder, str(alias_dest))
        follower = api.manager.add_link(
            package, url="https://example.test/c.bin", name="c.bin",
            skip_duplicates=False)
        self.assertEqual(Path(follower.path),
                         later / "MoveLocation" / "c.bin")

    def test_change_download_location_validates_params(self):
        api, log = self._api()
        package = api.manager.add_package("Validate")
        link = api.manager.add_link(
            package, url="https://example.test/a.bin", name="a.bin",
            size=10, skip_duplicates=False)
        dest = self.tmp / "dest"
        dest.mkdir()
        not_dir = self.tmp / "file.bin"
        not_dir.write_bytes(b"x")
        cases = [
            ({}, "invalid_params"),
            ({"uids": [], "folder": str(dest)}, "invalid_params"),
            ({"uids": [link.uid]}, "invalid_params"),
            ({"uids": [link.uid], "folder": "   "}, "invalid_params"),
            ({"uids": [link.uid], "folder": "relative"}, "invalid_params"),
            ({"uids": [link.uid], "folder": str(dest / ".." / "up")},
             "invalid_params"),
            ({"uids": [link.uid], "folder": str(not_dir)}, "invalid_params"),
            ({"uids": ["missing"], "folder": str(dest)}, "not_found"),
            ({"uids": [link.uid], "folder": str(dest), "extra": 1},
             "invalid_params"),
        ]
        for params, code in cases:
            with self.subTest(params=params):
                with self.assertRaises(AgentError) as caught:
                    api.dispatch("change_download_location", params)
                self.assertEqual(caught.exception.code, code)
        logged = log.query(tool="change_download_location",
                           code="invalid_params", limit=100)
        self.assertEqual(len(logged), 8)
        self.assertEqual(Path(link.path),
                         self.tmp / "downloads" / "Validate" / "a.bin")

    def test_change_download_location_reports_failed_move(self):
        api, log = self._api()
        package = api.manager.add_package("MoveFail")
        link = api.manager.add_link(
            package, url="https://example.test/fail.bin", name="fail.bin",
            size=10, skip_duplicates=False)
        link.state = State.PAUSED
        old_path = Path(link.path)
        old_part = Path(str(old_path) + ".part")
        old_part.parent.mkdir(parents=True, exist_ok=True)
        old_part.write_bytes(b"partial")
        dest = self.tmp / "fail-dest"
        dest.mkdir()
        with mock.patch.object(api.manager, "_move_partials",
                               return_value=False):
            failed = api.dispatch("change_download_location", {
                "uids": [link.uid], "folder": str(dest)})
        self.assertEqual(failed["moved"], 0)
        self.assertEqual(failed["pending"], 0)
        self.assertEqual(failed["failed"], [link.uid])
        self.assertEqual(failed["skipped"], [])
        self.assertEqual(Path(link.path), old_path)
        self.assertEqual(link.folder, "")
        self.assertTrue(old_part.exists())
        self.assertEqual(list(dest.iterdir()), [])
        failures = log.query(level="error", code="location_move_failed")
        self.assertEqual(len(failures), 1)
        failure = failures[0]
        self.assertEqual(failure["origin"], "app")
        self.assertEqual(failure["link_uid"], link.uid)
        self.assertIn("could not move partial files", failure["message"])
        self.assertEqual(failure["details"]["name"], "fail.bin")
        self.assertEqual(failure["details"]["path"], str(old_path))
        self.assertEqual(failure["details"]["folder"], str(dest))
        retried = api.dispatch("change_download_location", {
            "uids": [link.uid], "folder": str(dest)})
        self.assertEqual(retried["moved"], 1)
        self.assertEqual(retried["failed"], [])
        self.assertEqual(Path(link.path), dest / "fail.bin")
        self.assertEqual(link.folder, str(dest))
        self.assertEqual(len(log.query(code="location_move_failed")), 1)

    def test_change_download_location_pending_move_failure_is_logged(self):
        api, log = self._api(max_concurrent=1, chunks_per_file=1)
        payload = bytes(range(256)) * 2048 + b"api-pending-fail"
        dest = self.tmp / "pending-fail-dest"
        dest.mkdir()
        with LocalServer(payload, chunk_delay=0.03) as server:
            grabbed = api.dispatch("grab", {"urls": [server.url("/slow.bin")]})
            self.assertEqual(grabbed["queued"], 1)
            self.assertTrue(api.dispatch(
                "wait", {"target": "grabber", "timeout": 15})["reached"])
            moved = api.dispatch("move_to_downloads", {"start": True})
            uid = moved["uids"][0]
            link = api.manager.lookup(uid)[1]
            old_path = Path(link.path)
            deadline = time.time() + 15
            while time.time() < deadline and not (
                    link.state == State.ACTIVE and link.downloaded > 0):
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(link.state, State.ACTIVE, link.downloaded)
            result = api.dispatch("change_download_location", {
                "uids": [uid], "folder": str(dest)})
            self.assertEqual(result["moved"], 0)
            self.assertEqual(result["pending"], 1)
            self.assertEqual(result["failed"], [])
            deadline = time.time() + 15
            with mock.patch.object(api.manager, "_move_partials",
                                   return_value=False):
                while time.time() < deadline and not log.query(
                        level="error", code="location_move_failed"):
                    api.manager.tick()
                    api.pump(0.01)
            failures = log.query(level="error", code="location_move_failed")
            self.assertEqual(len(failures), 1)
            self.assertEqual(failures[0]["link_uid"], uid)
            self.assertEqual(failures[0]["details"]["folder"], str(dest))
            done = api.dispatch("wait", {"target": "downloads", "timeout": 30})
            self.assertTrue(done["reached"], done)
            self.assertEqual(link.state, State.FINISHED, link.error)
            self.assertEqual(Path(link.path), old_path)
            self.assertEqual(link.folder, "")
            self.assertEqual(old_path.read_bytes(), payload)
            self.assertFalse((dest / "slow.bin").exists())

    def test_change_download_location_pending_move_finished_first_is_logged(self):
        from jdlite.engines import Result

        api, log = self._api(max_concurrent=1)
        started = threading.Event()
        release = threading.Event()

        class FakeJob:
            def __init__(self, url, options, **kwargs):
                self.emit = kwargs.get("emit")
                self.dest = options.dest
                self.stop = threading.Event()
                self.cancelled = threading.Event()
                self.completed = None
                self.finalising = True

            def request_stop(self, pause=False):
                self.stop.set()

            def request_cancel(self):
                self.cancelled.set()
                self.stop.set()

            def run(self):
                started.set()
                release.wait(5)
                payload = b"finished before move"
                Path(self.dest).write_bytes(payload)
                return Result(str(self.dest), len(payload), {})

        dest = self.tmp / "finished-first-dest"
        dest.mkdir()
        with mock.patch("jdlite.manager.HttpJob", FakeJob):
            package = api.manager.add_package("FinishFirst")
            link = api.manager.add_link(
                package, url="https://example.test/finish-first.bin",
                name="finish-first.bin", size=22, skip_duplicates=False)
            old_path = Path(link.path)
            api.dispatch("start", {"uids": [link.uid]})
            deadline = time.time() + 5
            while time.time() < deadline and not started.is_set():
                api.manager.tick()
                api.pump(0.01)
            self.assertTrue(started.is_set())
            self.assertEqual(link.state, State.ACTIVE)
            result = api.dispatch("change_download_location", {
                "uids": [link.uid], "folder": str(dest)})
            self.assertEqual(result["moved"], 0)
            self.assertEqual(result["pending"], 1)
            self.assertEqual(result["failed"], [])
            self.assertEqual(result["skipped"], [])
            self.assertEqual(link.state, State.ACTIVE)
            # The finalising job publishes before the scheduled move runs.
            release.set()
            deadline = time.time() + 10
            while time.time() < deadline and link.state != State.FINISHED:
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(link.state, State.FINISHED, link.error)
            deadline = time.time() + 5
            while time.time() < deadline and not log.query(
                    level="error", code="location_move_failed"):
                api.manager.tick()
                api.pump(0.01)
            failures = log.query(level="error", code="location_move_failed")
            self.assertEqual(len(failures), 1)
            failure = failures[0]
            self.assertEqual(failure["origin"], "app")
            self.assertEqual(failure["link_uid"], link.uid)
            self.assertIn("finished", failure["message"])
            self.assertEqual(failure["details"]["name"], "finish-first.bin")
            self.assertEqual(failure["details"]["path"], str(old_path))
            self.assertEqual(failure["details"]["folder"], str(dest))
            self.assertEqual(failure["details"]["state"], "finished")
            self.assertEqual(Path(link.path), old_path)
            self.assertEqual(link.folder, "")
            self.assertEqual(old_path.read_bytes(), b"finished before move")
            self.assertFalse((dest / "finish-first.bin").exists())

    def test_change_download_location_pending_move_other_states_are_logged(self):
        from jdlite.engines import JobStopped

        api, log = self._api(max_concurrent=1)
        dest = self.tmp / "pending-state-dest"
        dest.mkdir()
        states = (State.SKIPPED, State.EXTRACTING, State.UNVERIFIED)
        for index, state in enumerate(states):
            with self.subTest(state=state):
                started = threading.Event()
                release = threading.Event()

                class FakeJob:
                    def __init__(self, url, options, **kwargs):
                        self.emit = kwargs.get("emit")
                        self.dest = options.dest
                        self.stop = threading.Event()
                        self.cancelled = threading.Event()
                        self.completed = None
                        self.finalising = False

                    def request_stop(self, pause=False):
                        self.stop.set()

                    def request_cancel(self):
                        self.cancelled.set()
                        self.stop.set()

                    def run(self):
                        started.set()
                        release.wait(5)
                        raise JobStopped(paused=True)

                try:
                    with mock.patch("jdlite.manager.HttpJob", FakeJob):
                        package = api.manager.add_package(f"PendingState{index}")
                        name = f"pending-{state}.bin"
                        link = api.manager.add_link(
                            package, url=f"https://example.test/{name}",
                            name=name, size=22, skip_duplicates=False)
                        old_path = Path(link.path)
                        api.dispatch("start", {"uids": [link.uid]})
                        deadline = time.time() + 5
                        while time.time() < deadline and not started.is_set():
                            api.manager.tick()
                            api.pump(0.01)
                        self.assertTrue(started.is_set())
                        self.assertEqual(link.state, State.ACTIVE)
                        result = api.dispatch("change_download_location", {
                            "uids": [link.uid], "folder": str(dest)})
                        self.assertEqual(result["moved"], 0)
                        self.assertEqual(result["pending"], 1)
                        self.assertEqual(result["failed"], [])
                        self.assertEqual(result["skipped"], [])
                        self.assertEqual(link.state, State.PAUSED)
                        self.assertIn(link.uid, api.manager._pending_moves)
                        # The link enters another state before its old job ends,
                        # so the scheduled move must not run.
                        api.manager._set_state(link.uid, state)
                        release.set()
                        deadline = time.time() + 5
                        while (time.time() < deadline
                               and link.uid in api.manager._pending_moves):
                            api.manager.tick()
                            api.pump(0.01)
                        self.assertNotIn(link.uid, api.manager._pending_moves)
                        failures = [
                            failure for failure in log.query(
                                level="error", code="location_move_failed")
                            if failure.get("link_uid") == link.uid
                        ]
                        self.assertEqual(len(failures), 1)
                        failure = failures[0]
                        self.assertEqual(failure["origin"], "app")
                        self.assertEqual(failure["tool"], "")
                        self.assertEqual(failure["plugin"], "")
                        self.assertEqual(failure["link_uid"], link.uid)
                        state_name = str(state)
                        self.assertIn(state_name, failure["message"])
                        self.assertEqual(failure["details"]["name"], name)
                        self.assertEqual(failure["details"]["path"], str(old_path))
                        self.assertEqual(failure["details"]["folder"], str(dest))
                        self.assertEqual(failure["details"]["state"], state_name)
                        self.assertEqual(link.state, state)
                        self.assertEqual(Path(link.path), old_path)
                        self.assertEqual(link.folder, "")
                        self.assertFalse((dest / name).exists())
                finally:
                    release.set()

    def test_change_download_location_moves_active_download_and_resumes(self):
        api, _log = self._api(max_concurrent=1, chunks_per_file=1)
        payload = bytes(range(256)) * 2048 + b"api-location"
        dest = self.tmp / "active-moved"
        dest.mkdir()
        with LocalServer(payload, chunk_delay=0.03) as server:
            grabbed = api.dispatch("grab", {"urls": [server.url("/slow.bin")]})
            self.assertEqual(grabbed["queued"], 1)
            self.assertTrue(api.dispatch(
                "wait", {"target": "grabber", "timeout": 15})["reached"])
            moved = api.dispatch("move_to_downloads", {"start": True})
            uid = moved["uids"][0]
            link = api.manager.lookup(uid)[1]
            old_path = Path(link.path)
            old_part = Path(str(old_path) + ".part")
            deadline = time.time() + 15
            while time.time() < deadline and not (
                    link.state == State.ACTIVE and old_part.exists()
                    and link.downloaded >= len(payload) // 2):
                api.manager.tick()
                api.pump(0.01)
            self.assertEqual(link.state, State.ACTIVE, link.downloaded)
            result = api.dispatch("change_download_location", {
                "uids": [uid], "folder": str(dest)})
            self.assertEqual(result["moved"], 0)
            self.assertEqual(result["pending"], 1)
            self.assertEqual(result["failed"], [])
            self.assertEqual(result["skipped"], [])
            self.assertEqual(link.state, State.PAUSED)
            done = api.dispatch("wait", {"target": "downloads", "timeout": 30})
            self.assertTrue(done["reached"], done)
            self.assertEqual(link.state, State.FINISHED, link.error)
            target = dest / "slow.bin"
            self.assertEqual(Path(link.path), target)
            self.assertEqual(link.folder, str(dest))
            self.assertEqual(target.read_bytes(), payload)
            self.assertFalse(old_part.exists())
            self.assertLess(server.served(), len(payload) * 7 // 5)

    def test_plugin_failures_are_logged_by_checker_and_manager(self):
        api, log = self._api()
        analyzer = Analyzer(api.settings, api.accounts, lambda *a, **k: None,
                            agent_log=log)
        with mock.patch("jdlite.extractor.inspect_link",
                        side_effect=RuntimeError("plugin exploded")):
            analyzer.run(["https://ex-load.com/abcdefghijkl"])
        check_failures = log.query(plugin="exload", code="hoster_check_failed")
        self.assertEqual(len(check_failures), 1)
        record = check_failures[0]
        self.assertEqual(record["origin"], "plugin")
        self.assertEqual(record["plugin"], "exload")
        self.assertIn("plugin exploded", record["message"])
        self.assertEqual(record["details"]["url"],
                         "https://ex-load.com/abcdefghijkl")
        self.assertEqual(record["details"]["error_type"], "RuntimeError")

        package = api.manager.add_package("PluginFailure")
        link = api.manager.add_link(
            package, url="https://ex-load.com/d/abc123", name="x.rar", size=10)
        link.meta["attempts"] = 2
        api.manager._on_failed(package, link,
                               "this file is for premium users only")
        download_failures = log.query(plugin="exload", code="download_failed")
        self.assertEqual(len(download_failures), 1)
        fail = download_failures[0]
        self.assertEqual(fail["origin"], "plugin")
        self.assertEqual(fail["plugin"], "exload")
        self.assertEqual(fail["link_uid"], link.uid)
        self.assertIn("premium users only", fail["message"])
        self.assertEqual(fail["details"]["attempts"], 3)
        self.assertEqual(api.manager.lookup(link.uid)[1].state, State.FAILED)

    # ------------------------------------------------------------------ waiting
    def test_wait_timeout_for_paused_work_is_not_an_error(self):
        api, log = self._api()
        package = api.manager.add_package("Paused")
        link = api.manager.add_link(
            package, url="https://example.test/slow.bin", name="slow.bin",
            size=100)
        api.manager.pause_links([link.uid])
        result = api.dispatch("wait", {"target": "queue", "timeout": 0.08})
        self.assertFalse(result["reached"])
        self.assertFalse(result["stopped"])
        self.assertEqual(result["target"], "downloads")
        self.assertGreaterEqual(result["waited"], 0.05)
        self.assertEqual(result["status"]["counts"]["paused"], 1)
        self.assertEqual(result["status"]["pending"], 1)
        self.assertEqual(log.query(tool="wait"), [])

    def test_wait_stops_when_stop_event_is_set(self):
        api, log = self._api()
        package = api.manager.add_package("Waiting")
        link = api.manager.add_link(
            package, url="https://example.test/wait.bin", name="wait.bin",
            size=100)
        api.manager.pause_links([link.uid])
        stop = threading.Event()
        api.stop_event = stop
        timer = threading.Timer(0.08, stop.set)
        timer.start()
        try:
            started = time.monotonic()
            result = api.dispatch("wait", {"target": "downloads", "timeout": 5})
            elapsed = time.monotonic() - started
        finally:
            timer.cancel()
            api.stop_event = None
        self.assertFalse(result["reached"])
        self.assertTrue(result["stopped"])
        self.assertLess(elapsed, 1.0)
        self.assertEqual(log.query(tool="wait"), [])

    # ------------------------------------------------------------------ challenges
    def test_challenge_endpoints_resume_password_and_skip(self):
        api, log = self._api()
        package = api.manager.add_package("Password")
        link = api.manager.add_link(
            package, url="https://example.test/pass.bin", name="pass.bin",
            size=4)
        api.manager._enter_password(package, link, "File password required",
                                    url=link.url)
        listing = api.dispatch("challenges")
        self.assertEqual(listing["count"], 1)
        entry = listing["challenges"][0]
        self.assertEqual(entry["uid"], link.uid)
        self.assertEqual(entry["kind"], "password")
        self.assertEqual(entry["reason"], "File password required")
        self.assertEqual(entry["provider"], "Password")
        self.assertEqual(entry["url"], link.url)

        with self.assertRaises(AgentError) as caught:
            api.dispatch("resume_challenge", {
                "uid": link.uid, "input": "sid=abc"})
        self.assertEqual(caught.exception.code, "conflict")
        with self.assertRaises(AgentError) as caught:
            api.dispatch("resume_password", {
                "uid": link.uid, "password": "   "})
        self.assertEqual(caught.exception.code, "invalid_params")

        resumed = api.dispatch("resume_password", {
            "uid": link.uid, "password": "pw"})
        self.assertEqual(resumed["resumed"], link.uid)
        self.assertEqual(api.dispatch("challenges")["count"], 0)
        self.assertEqual(api.manager.lookup(link.uid)[1].state, State.QUEUED)
        self.assertEqual(api.manager._link_passwords[link.uid], "pw")

        second = api.manager.add_package("Captcha")
        link2 = api.manager.add_link(
            second, url="https://example.test/cap.bin", name="cap.bin",
            size=4)
        api.manager._enter_challenge(second, link2, "Captcha required",
                                     "hCaptcha")
        skipped = api.dispatch("skip_challenge", {"uid": link2.uid})
        self.assertEqual(skipped["skipped"], link2.uid)
        self.assertEqual(api.manager.lookup(link2.uid)[1].state, State.FAILED)
        self.assertEqual(api.manager.lookup(link2.uid)[1].error,
                         "captcha not solved")
        with self.assertRaises(AgentError) as caught:
            api.dispatch("skip_challenge", {"uid": "missing"})
        self.assertEqual(caught.exception.code, "not_found")
        self.assertTrue(log.query(tool="resume_challenge"))

    # ------------------------------------------------------------------ settings
    def test_config_get_set_persists_and_invalid_calls_are_logged(self):
        api, log = self._api()
        initial = api.dispatch("config_get")["settings"]
        self.assertEqual(initial["max_concurrent"], 2)
        self.assertFalse(initial["show_gui_when_headless"])
        self.assertFalse(initial["auto_retry_failed"])
        self.assertNotIn("password", initial)
        self.assertNotIn("extract_passwords", initial)
        self.assertNotIn("proxy", initial)
        self.assertIn("proxy_configured", initial)

        new_dir = self.tmp / "new-downloads"
        api.on_config_changed = mock.Mock()
        updated = api.dispatch("config_set", {
            "show_gui_when_headless": True,
            "max_concurrent": 5,
            "chunks_per_file": 99,
            "max_per_host": 4,
            "retries": 2,
            "timeout": 60,
            "speed_limit_enabled": True,
            "speed_limit_kib": 128,
            "download_dir": str(new_dir),
            "folder_per_package": False,
            "auto_start": False,
            "auto_retry_failed": True,
            "auto_extract": True,
            "extract_delete_archive": True,
            "extract_subfolder": False,
            "probe_links": False,
            "notify": True,
            "ytdlp_path": " /opt/bin/yt-dlp ",
        })
        self.assertEqual(updated["updated"], sorted(updated["updated"]))
        summary = updated["settings"]
        self.assertEqual(summary["max_concurrent"], 5)
        self.assertEqual(summary["chunks_per_file"], 99)
        self.assertTrue(summary["auto_retry_failed"])
        self.assertEqual(summary["max_per_host"], 4)
        self.assertEqual(summary["retries"], 2)
        self.assertEqual(summary["timeout"], 60)
        self.assertTrue(summary["speed_limit_enabled"])
        self.assertEqual(summary["speed_limit_kib"], 128)
        self.assertEqual(summary["download_dir"], str(new_dir))
        self.assertFalse(summary["folder_per_package"])
        self.assertFalse(summary["auto_start"])
        self.assertTrue(summary["auto_extract"])
        self.assertTrue(summary["extract_delete_archive"])
        self.assertFalse(summary["extract_subfolder"])
        self.assertFalse(summary["probe_links"])
        self.assertTrue(summary["notify"])
        self.assertTrue(summary["show_gui_when_headless"])
        self.assertEqual(summary["ytdlp_path"], "/opt/bin/yt-dlp")
        api.on_config_changed.assert_called_once_with()
        saved = load_settings()
        self.assertEqual(saved.max_concurrent, 5)
        self.assertTrue(saved.show_gui_when_headless)
        self.assertEqual(saved.download_dir, str(new_dir))
        self.assertFalse(saved.folder_per_package)
        self.assertTrue(saved.auto_retry_failed)
        self.assertEqual(saved.chunks_per_file, 99)
        self.assertTrue(saved.speed_limit_enabled)
        self.assertEqual(saved.speed_limit_kib, 128)
        self.assertEqual(api.manager._destination_scope_at,
                         (str(new_dir), False))

        for params in (
            {"password": "x"},
            {"max_concurrent": "5"},
            {"max_concurrent": 99},
            {"chunks_per_file": 100},
            {"timeout": True},
            {"download_dir": "relative/path"},
            {"ytdlp_path": None},
        ):
            with self.subTest(params=params):
                with self.assertRaises(AgentError) as caught:
                    api.dispatch("config_set", params)
                self.assertEqual(caught.exception.code, "invalid_params")
        with self.assertRaises(AgentError) as caught:
            api.dispatch("config_set", {})
        self.assertEqual(caught.exception.code, "invalid_params")
        logged = log.query(tool="config_set", code="invalid_params", limit=100)
        self.assertEqual(len(logged), 8)
        self.assertTrue(all(item["origin"] == "tool" for item in logged))
        cleared = api.dispatch("log_clear")
        self.assertTrue(cleared["cleared"])
        self.assertGreaterEqual(cleared["removed_files"], 1)
        self.assertEqual(api.dispatch("log_query")["count"], 0)

    def test_settings_dialog_show_gui_when_headless_checkbox(self):
        from jdlite.ui.settings_dialog import SettingsDialog

        settings = Settings(download_dir=str(self.tmp / "dialog-downloads"))
        self.assertFalse(settings.show_gui_when_headless)
        dialog = SettingsDialog(settings, {})
        try:
            self.assertFalse(dialog.show_gui_when_headless.isChecked())
            self.assertIn("headless", dialog.show_gui_when_headless.text().lower())
            dialog.show_gui_when_headless.setChecked(True)
            dialog.accept()
            self.assertTrue(dialog.updated.show_gui_when_headless)
            save_settings(dialog.updated)
        finally:
            dialog.deleteLater()
        self.assertTrue(load_settings().show_gui_when_headless)

        dialog = SettingsDialog(load_settings(), {})
        try:
            self.assertTrue(dialog.show_gui_when_headless.isChecked())
            dialog.show_gui_when_headless.setChecked(False)
            dialog.accept()
            self.assertFalse(dialog.updated.show_gui_when_headless)
            save_settings(dialog.updated)
        finally:
            dialog.deleteLater()
        self.assertFalse(load_settings().show_gui_when_headless)
        self.assertTrue(Settings.from_dict(
            {"show_gui_when_headless": True}).show_gui_when_headless)

    def test_headless_window_visibility_follows_setting(self):
        api, _log = self._api(show_gui_when_headless=True)
        stopped = threading.Event()
        window = _create_headless_window(api, stopped.set)
        try:
            api.window = window
            api.on_config_changed = window.on_settings_saved
            window.show()
            self.assertTrue(window.isVisible())
            self.assertEqual(window.windowTitle(), "JDLite — Headless agent")
            status = api.dispatch("status")
            self.assertTrue(status["gui_window"])
            self.assertTrue(status["gui_open"])
            self.assertTrue(status["show_gui_when_headless"])

            def dialog_replacing(**changes):
                class FakeDialog:
                    DialogCode = QDialog.DialogCode

                    def __init__(self, settings, colors, parent=None):
                        self.updated = copy.copy(settings)
                        for key, value in changes.items():
                            setattr(self.updated, key, value)

                    def exec(self):
                        return QDialog.DialogCode.Accepted

                return FakeDialog

            # Hiding the window by hand (tray close or minimise) is not undone
            # by saving an unrelated setting from the agent API.
            window.hide()
            self.assertFalse(window.isVisible())
            api.dispatch("config_set", {"max_concurrent": 4})
            api.dispatch("config_set", {"chunks_per_file": 99})
            api.dispatch("config_set", {"auto_retry_failed": True})
            window._periodic()
            self.assertEqual(window.concurrent_box.value(), 4,
                             "the toolbar selector ignored the agent config")
            self.assertEqual(window.threads_box.value(), 99,
                             "the threads selector ignored the agent config")
            self.assertTrue(window.auto_retry_button.isChecked(),
                            "the auto-retry button ignored the agent config")
            self.assertFalse(window.isVisible())
            self.assertFalse(api.dispatch("status")["gui_open"])

            # show_window reveals the hand-hidden window.
            shown = api.dispatch("show_window")
            self.assertEqual(shown, {"shown": True, "gui_open": True})
            self.assertTrue(window.isVisible())
            self.assertTrue(api.dispatch("status")["gui_open"])

            # show_window can also pass URLs to the window's LinkGrabber.
            with mock.patch.object(window, "_analyze") as analyze:
                sent = api.dispatch("show_window", {
                    "urls": ["https://example.test/a", "https://example.test/b"]})
            self.assertEqual(sent["queued"], 2)
            analyze.assert_called_once_with([
                "https://example.test/a", "https://example.test/b"])
            for bad_urls in ([], [""], "https://example.test/a"):
                with self.subTest(bad_urls=bad_urls):
                    with self.assertRaises(AgentError) as caught:
                        api.dispatch("show_window", {"urls": bad_urls})
                    self.assertEqual(caught.exception.code, "invalid_params")

            # Unchecking the box in the Settings dialog hides the window.
            window.show()
            self.assertTrue(window.isVisible())
            with mock.patch(
                "jdlite.ui.mainwindow.SettingsDialog",
                dialog_replacing(show_gui_when_headless=False),
            ):
                window._open_settings()
            self.assertFalse(api.settings.show_gui_when_headless)
            self.assertFalse(window.isVisible())
            self.assertFalse(api.dispatch("status")["gui_open"])
            with self.assertRaises(AgentError) as caught:
                api.dispatch("show_window")
            self.assertEqual(caught.exception.code, "gui_disabled")

            # Turning the setting on again opens it.
            result = api.dispatch("config_set", {
                "show_gui_when_headless": True})
            self.assertTrue(result["settings"]["show_gui_when_headless"])
            self.assertTrue(window.isVisible())
            self.assertTrue(api.dispatch("status")["gui_open"])

            # Saving an unrelated setting through the dialog also leaves a
            # hand-hidden window hidden while the checkbox stays on.
            window.hide()
            with mock.patch(
                "jdlite.ui.mainwindow.SettingsDialog",
                dialog_replacing(max_concurrent=3),
            ):
                window._open_settings()
            self.assertTrue(api.settings.show_gui_when_headless)
            self.assertFalse(window.isVisible())
            self.assertFalse(api.dispatch("status")["gui_open"])
            reopened = api.dispatch("show_window")
            self.assertTrue(reopened["shown"])
            self.assertTrue(window.isVisible())

            # Changing the checkbox value off and on reveals it again.
            api.dispatch("config_set", {"show_gui_when_headless": False})
            api.dispatch("config_set", {"show_gui_when_headless": True})
            self.assertTrue(window.isVisible())

            window.on_settings_saved = None
            window.headless_stop = stopped.set
            window._really_quit = True
            window.close()
            self.assertTrue(stopped.is_set())
        finally:
            window.on_settings_saved = None
            window.headless_stop = None
            if window.isVisible():
                window._really_quit = True
                window.close()
            if api is not None:
                api.on_config_changed = None
                api.window = None

    def test_show_window_requires_attached_window(self):
        api, _log = self._api(show_gui_when_headless=True)
        with self.assertRaises(AgentError) as caught:
            api.dispatch("show_window")
        self.assertEqual(caught.exception.code, "gui_unavailable")
        api.settings.show_gui_when_headless = False
        with self.assertRaises(AgentError) as caught:
            api.dispatch("show_window")
        self.assertEqual(caught.exception.code, "gui_disabled")

    # ------------------------------------------------------------------ validation
    def test_config_lock_blocks_a_second_owner(self):
        path = self.tmp / "config" / "jdlite" / "agent.lock"
        first = AgentLock(path)
        self.assertFalse(agent_lock_held(path))
        first.acquire()
        self.addCleanup(first.release)
        self.assertTrue(agent_lock_held(path))
        with self.assertRaises(AgentError) as caught:
            AgentLock(path).acquire()
        self.assertEqual(caught.exception.code, "already_running")
        first.release()
        self.assertFalse(agent_lock_held(path))
        with AgentLock(path):
            self.assertTrue(agent_lock_held(path))
        self.assertFalse(agent_lock_held(path))
        api = AgentAPI(
            settings=Settings(download_dir=str(self.tmp / "locked-downloads"),
                              notify=False, clipboard_monitor=False),
            agent_log=AgentLog(self.tmp / "lock-log.jsonl"),
        )
        try:
            self.assertTrue(agent_lock_held(path))
            with self.assertRaises(AgentError) as caught:
                AgentAPI(
                    settings=Settings(download_dir=str(self.tmp / "other"),
                                      notify=False, clipboard_monitor=False),
                    agent_log=AgentLog(self.tmp / "other-log.jsonl"),
                )
            self.assertEqual(caught.exception.code, "already_running")
        finally:
            api.close()
        self.assertFalse(agent_lock_held(path))

    def test_invalid_requests_are_logged_except_log_methods(self):
        api, log = self._api()
        with self.assertRaises(AgentError) as caught:
            api.dispatch("no_such_method", {})
        self.assertEqual(caught.exception.code, "unknown_method")
        self.assertIn("grab", caught.exception.details["methods"])
        with self.assertRaises(AgentError) as caught:
            api.dispatch("status", {"extra": True})
        self.assertEqual(caught.exception.code, "invalid_params")
        with self.assertRaises(AgentError) as caught:
            api.dispatch("grab", {"urls": "https://example.test/a"})
        self.assertEqual(caught.exception.code, "invalid_params")
        with self.assertRaises(AgentError) as caught:
            api.dispatch("log_report", {"message": ""})
        self.assertEqual(caught.exception.code, "invalid_params")

        records = log.query(limit=100)
        tools = {item["tool"] for item in records}
        self.assertEqual(tools, {"no_such_method", "status", "grab"})
        self.assertTrue(all(item["origin"] == "tool" for item in records))
        self.assertEqual(
            next(item for item in records if item["tool"] == "status")["code"],
            "invalid_params")
        self.assertEqual(
            next(item for item in records
                 if item["tool"] == "no_such_method")["code"],
            "unknown_method")

        with self.assertRaises(AgentError) as caught:
            rpc_call("ping", socket_path=self.tmp / "missing.sock", timeout=1)
        self.assertEqual(caught.exception.code, "connection_error")
        self.assertIn("jdlite agent serve", caught.exception.message)
        for bad_timeout in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(timeout=bad_timeout):
                with self.assertRaises(AgentError) as caught:
                    rpc_call("ping", socket_path=self.tmp / "missing.sock",
                             timeout=bad_timeout)
                self.assertEqual(caught.exception.code, "invalid_params")

    # ------------------------------------------------------------------ socket
    def test_socket_server_protocol_conflicts_and_cli(self):
        log = AgentLog(self.tmp / "server-log.jsonl")
        fake = _FakeAPI(log)
        sock = self.tmp / "agent.sock"
        server = AgentServer(fake, sock).start()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3.0)
        self.addCleanup(server.stop)

        self.assertTrue(agent_daemon_running(sock))
        self.assertEqual(rpc_call("ping", socket_path=sock), {
            "ok": True, "pid": 4242})
        with self.assertRaises(AgentError) as caught:
            rpc_call("boom", socket_path=sock)
        self.assertEqual(caught.exception.code, "test_error")
        with self.assertRaises(AgentError) as caught:
            rpc_call("unknown", socket_path=sock)
        self.assertEqual(caught.exception.code, "unknown_method")

        # A second server refuses to replace the live socket.
        with self.assertRaises(AgentError) as caught:
            AgentServer(_FakeAPI(log), sock).start()
        self.assertEqual(caught.exception.code, "already_running")
        self.assertEqual(rpc_call("ping", socket_path=sock)["pid"], 4242)

        # CLI `call` uses the same client path and exits non-zero on errors.
        out = io.StringIO()
        with redirect_stdout(out):
            code = agent_main(["call", "ping", "--socket", str(sock)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["result"]["pid"], 4242)
        out = io.StringIO()
        with redirect_stdout(out):
            code = agent_main(["call", "unknown", "--socket", str(sock)])
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "unknown_method")

        bad = _raw_request(sock, b"{not json\n")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "bad_request")
        self.assertEqual(len(log.query(tool="agent.server", code="bad_request")), 1)

        with mock.patch("jdlite.agent_api.MAX_REQUEST_BYTES", 32):
            oversized = _raw_request(sock, b"{" + b"x" * 100 + b"}\n")
        self.assertFalse(oversized["ok"])
        self.assertEqual(oversized["error"]["code"], "bad_request")
        self.assertIn("larger than 32", oversized["error"]["message"])
        self.assertEqual(len(log.query(tool="agent.server", code="bad_request")), 2)

        result = rpc_call("shutdown", socket_path=sock)
        self.assertEqual(result, {"stopping": True})
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive())
        server.stop()
        self.assertFalse(sock.exists())
        self.assertFalse(agent_daemon_running(sock))

    def test_socket_start_rejects_bad_paths(self):
        log = AgentLog(self.tmp / "bad-socket-log.jsonl")
        conflict = self.tmp / "not-a-socket"
        conflict.write_text("keep me", encoding="utf-8")
        with self.assertRaises(AgentError) as caught:
            AgentServer(_FakeAPI(log), conflict).start()
        self.assertEqual(caught.exception.code, "socket_conflict")
        self.assertEqual(conflict.read_text(encoding="utf-8"), "keep me")
        long_path = self.tmp / ("x" * 120)
        with self.assertRaises(AgentError) as caught:
            AgentServer(_FakeAPI(log), long_path).start()
        self.assertEqual(caught.exception.code, "socket_error")
        self.assertIn("too long", caught.exception.message)

    # ------------------------------------------------------------------ daemon
    def test_daemon_subprocess_cli_report_logs_and_shutdown(self):
        root = self.tmp / "daemon"
        sock = self.tmp / "agent.sock"
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
            env.pop(key, None)
        env.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "PYTHONPATH": str(repo) + os.pathsep + env.get("PYTHONPATH", ""),
        })
        wrapper = (
            "import sys\n"
            "import jdlite.agent_api as api\n"
            "api.gui_is_running = lambda: False\n"
            "from jdlite.agent_cli import agent_main\n"
            "sys.exit(agent_main(sys.argv[1:]))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper, "serve", "--socket", str(sock)],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )

        def stop_proc() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

        self.addCleanup(stop_proc)

        ping = None
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _out, err = proc.communicate()
                self.fail(f"daemon exited early ({proc.returncode}): {err}")
            try:
                ping = rpc_call("ping", socket_path=sock, timeout=2.0)
                break
            except AgentError as exc:
                if exc.code not in ("connection_error", "timeout"):
                    self.fail(f"unexpected start error: {exc.to_dict()}")
                time.sleep(0.1)
        if ping is None:
            self.fail("daemon did not answer ping before the timeout")
        self.assertEqual(ping["pid"], proc.pid)
        self.assertTrue(agent_daemon_running(sock))
        with mock.patch.dict(os.environ,
                             {"XDG_CONFIG_HOME": str(root / "config")}):
            self.assertTrue(agent_lock_held())

        def cli(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-m", "jdlite", "agent", *args,
                 "--socket", str(sock)],
                cwd=repo, env=env, capture_output=True, text=True, timeout=60,
            )

        status_run = cli("call", "status")
        self.assertEqual(status_run.returncode, 0, status_run.stderr)
        status_payload = json.loads(status_run.stdout)
        self.assertTrue(status_payload["ok"])
        status = status_payload["result"]
        self.assertEqual(status["pid"], proc.pid)
        self.assertEqual(status["links"], 0)
        self.assertFalse(status["grabber_busy"])

        # Full headless workflow with no display and no pre-existing Qt GUI
        # application: the daemon must keep its QCoreApplication alive.
        payload = b"daemon-agent-payload-" * 600
        with LocalServer(payload) as server:
            grab_run = cli("call", "grab",
                           json.dumps({"urls": [server.url("/file.bin")]}))
            self.assertEqual(grab_run.returncode, 0, grab_run.stderr)
            self.assertEqual(json.loads(grab_run.stdout)["result"]["queued"], 1)
            grab_wait = cli("call", "wait",
                            json.dumps({"target": "grabber", "timeout": 30}))
            self.assertEqual(grab_wait.returncode, 0, grab_wait.stderr)
            grab_result = json.loads(grab_wait.stdout)["result"]
            self.assertTrue(grab_result["reached"], grab_wait.stdout)
            self.assertEqual(grab_result["status"]["grabbed_links"], 1)
            listed = cli("call", "grabber_list")
            grabbed = json.loads(listed.stdout)["result"]["packages"][0]["links"][0]
            self.assertEqual(grabbed["name"], "file.bin")
            moved = cli("call", "move_to_downloads",
                        json.dumps({"start": True}))
            self.assertEqual(moved.returncode, 0, moved.stderr)
            moved_result = json.loads(moved.stdout)["result"]
            self.assertEqual(moved_result["moved"], 1)
            self.assertEqual(moved_result["added"], 1)
            uid = moved_result["uids"][0]
            done_run = cli("call", "wait",
                           json.dumps({"target": "downloads", "timeout": 30}))
            self.assertEqual(done_run.returncode, 0, done_run.stderr)
            done = json.loads(done_run.stdout)["result"]
            self.assertTrue(done["reached"], done_run.stdout)
            self.assertEqual(done["status"]["counts"]["finished"], 1)
            downloads_run = cli("call", "downloads_list",
                                json.dumps({"state": "finished"}))
            finished = json.loads(downloads_run.stdout)["result"]["packages"][0]["links"][0]
            self.assertEqual(finished["uid"], uid)
            self.assertEqual(finished["size"], len(payload))
            path = Path(finished["path"])
            self.assertEqual(path.read_bytes(), payload)
            removed_run = cli("call", "remove_downloads",
                              json.dumps({"uids": [uid], "delete_files": True}))
            self.assertEqual(removed_run.returncode, 0, removed_run.stderr)
            self.assertFalse(path.exists())

        details = json.dumps({
            "token": "hidden-value",
            "url": "https://example.test/page",
            "stage": "download2",
        })
        report_run = cli(
            "report", "page parse failed", "--plugin", "exload",
            "--tool", "parser", "--code", "parse_failed",
            "--details", details,
        )
        self.assertEqual(report_run.returncode, 0, report_run.stderr)
        report_payload = json.loads(report_run.stdout)
        record = report_payload["result"]["record"]
        self.assertEqual(record["origin"], "plugin")
        self.assertEqual(record["tool"], "parser")
        self.assertEqual(record["plugin"], "exload")
        self.assertEqual(record["code"], "parse_failed")
        self.assertEqual(record["level"], "error")
        self.assertEqual(record["message"], "page parse failed")
        self.assertEqual(record["details"]["token"], "[redacted]")
        self.assertEqual(record["details"]["url"],
                         "https://example.test/page")

        log_path = root / "cache" / "jdlite" / "logs" / "agent-log.jsonl"
        self.assertTrue(log_path.exists())
        self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)
        raw = log_path.read_text(encoding="utf-8")
        self.assertIn("page parse failed", raw)
        self.assertNotIn("hidden-value", raw)

        logs_run = cli("logs", "--plugin", "exload", "--limit", "5")
        self.assertEqual(logs_run.returncode, 0, logs_run.stderr)
        logs_payload = json.loads(logs_run.stdout)
        records = logs_payload["result"]["records"]
        self.assertEqual(logs_payload["result"]["count"], 1)
        self.assertEqual(logs_payload["result"]["path"], str(log_path))
        self.assertEqual(records[0]["id"], record["id"])

        unknown_run = cli("call", "missing_method")
        self.assertEqual(unknown_run.returncode, 1)
        unknown_payload = json.loads(unknown_run.stdout)
        self.assertFalse(unknown_payload["ok"])
        self.assertEqual(unknown_payload["error"]["code"], "unknown_method")
        auto_logs = cli("logs", "--tool", "missing_method", "--limit", "5")
        self.assertEqual(auto_logs.returncode, 0, auto_logs.stderr)
        auto_records = json.loads(auto_logs.stdout)["result"]["records"]
        self.assertEqual(len(auto_records), 1)
        self.assertEqual(auto_records[0]["origin"], "tool")
        self.assertEqual(auto_records[0]["code"], "unknown_method")

        second = subprocess.Popen(
            [sys.executable, "-c", wrapper, "serve", "--socket", str(sock)],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        _second_out, second_err = second.communicate(timeout=20)
        self.assertEqual(second.returncode, 1)
        error_lines = [line for line in second_err.splitlines()
                       if line.strip().startswith("{")]
        self.assertTrue(error_lines, second_err)
        second_error = json.loads(error_lines[-1])
        self.assertFalse(second_error["ok"])
        self.assertEqual(second_error["error"]["code"], "already_running")
        self.assertEqual(rpc_call("ping", socket_path=sock)["pid"], proc.pid)

        shutdown_run = cli("call", "shutdown")
        self.assertEqual(shutdown_run.returncode, 0, shutdown_run.stderr)
        self.assertEqual(json.loads(shutdown_run.stdout)["result"],
                         {"stopping": True})
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertFalse(sock.exists())
        with mock.patch.dict(os.environ,
                             {"XDG_CONFIG_HOME": str(root / "config")}):
            self.assertFalse(agent_lock_held())
        ready = json.loads(out)
        self.assertTrue(ready["ok"])
        self.assertEqual(ready["result"]["listening"], str(sock))
        self.assertEqual(ready["result"]["pid"], proc.pid)

        # Without a daemon, report and logs use the local default log directly.
        offline_report = subprocess.run(
            [sys.executable, "-m", "jdlite", "agent", "report",
             "offline failure", "--tool", "mytool", "--code", "offline_code",
             "--details", json.dumps({"token": "offline-secret"})],
            cwd=repo, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(offline_report.returncode, 0, offline_report.stderr)
        offline_record = json.loads(offline_report.stdout)["result"]["record"]
        self.assertEqual(offline_record["origin"], "tool")
        self.assertEqual(offline_record["tool"], "mytool")
        self.assertEqual(offline_record["code"], "offline_code")
        self.assertEqual(offline_record["details"]["token"], "[redacted]")
        raw = log_path.read_text(encoding="utf-8")
        self.assertIn("offline failure", raw)
        self.assertNotIn("offline-secret", raw)

        offline_logs = subprocess.run(
            [sys.executable, "-m", "jdlite", "agent", "logs",
             "--tool", "mytool"],
            cwd=repo, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(offline_logs.returncode, 0, offline_logs.stderr)
        offline_result = json.loads(offline_logs.stdout)["result"]
        self.assertEqual(offline_result["count"], 1)
        self.assertEqual(offline_result["records"][0]["id"], offline_record["id"])
        self.assertEqual(offline_result["path"], str(log_path))
        offline_bad = subprocess.run(
            [sys.executable, "-m", "jdlite", "agent", "report", "   "],
            cwd=repo, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(offline_bad.returncode, 1)
        self.assertEqual(json.loads(offline_bad.stdout)["error"]["code"],
                         "invalid_params")

    def test_daemon_setting_opens_window_and_can_toggle(self):
        root = self.tmp / "gui-daemon"
        sock = self.tmp / "gui.sock"
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
        env.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "PYTHONPATH": str(repo) + os.pathsep + env.get("PYTHONPATH", ""),
            "QT_QPA_PLATFORM": "offscreen",
        })
        settings_path = root / "config" / "jdlite" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({
            "download_dir": str(root / "downloads"),
            "show_gui_when_headless": True,
            "notify": False,
            "clipboard_monitor": False,
            "tray_enabled": False,
            "close_to_tray": False,
        }), encoding="utf-8")
        wrapper = (
            "import sys\n"
            "import jdlite.agent_api as api\n"
            "api.gui_is_running = lambda: False\n"
            "from jdlite.agent_cli import agent_main\n"
            "sys.exit(agent_main(sys.argv[1:]))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper, "serve", "--socket", str(sock)],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )

        def stop_proc() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

        self.addCleanup(stop_proc)
        ping = None
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _out, err = proc.communicate()
                self.fail(f"daemon exited early ({proc.returncode}): {err}")
            try:
                ping = rpc_call("ping", socket_path=sock, timeout=2.0)
                break
            except AgentError as exc:
                if exc.code not in ("connection_error", "timeout"):
                    self.fail(f"unexpected start error: {exc.to_dict()}")
                time.sleep(0.1)
        if ping is None:
            self.fail("daemon with window did not answer ping before the timeout")
        self.assertEqual(ping["pid"], proc.pid)
        status = rpc_call("status", socket_path=sock)
        self.assertTrue(status["gui_open"], status)

        payload = b"gui-agent-payload-" * 100
        with LocalServer(payload) as server:
            grabbed = rpc_call("grab", {"urls": [server.url("/file.bin")]},
                               socket_path=sock)
            self.assertEqual(grabbed["queued"], 1)
            waited = rpc_call("wait", {"target": "grabber", "timeout": 20},
                              socket_path=sock, timeout=30)
            self.assertTrue(waited["reached"], waited)
            self.assertEqual(waited["status"]["grabbed_links"], 1)
            self.assertTrue(waited["status"]["gui_open"])
            cleared = rpc_call("clear_grabber", socket_path=sock)
            self.assertEqual(cleared["cleared"], 1)

        hidden = rpc_call("config_set", {"show_gui_when_headless": False},
                          socket_path=sock)
        self.assertFalse(hidden["settings"]["show_gui_when_headless"])
        self.assertFalse(rpc_call("status", socket_path=sock)["gui_open"])
        shown = rpc_call("config_set", {"show_gui_when_headless": True},
                         socket_path=sock)
        self.assertTrue(shown["settings"]["show_gui_when_headless"])
        self.assertTrue(rpc_call("status", socket_path=sock)["gui_open"])

        self.assertEqual(rpc_call("shutdown", socket_path=sock),
                         {"stopping": True})
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertFalse(sock.exists())
        ready = json.loads(out)
        self.assertTrue(ready["ok"])
        self.assertTrue(ready["result"]["gui"])
        self.assertEqual(ready["result"]["listening"], str(sock))

    def test_launcher_shows_hidden_headless_window(self):
        root = self.tmp / "show-daemon"
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
        env.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "PYTHONPATH": str(repo) + os.pathsep + env.get("PYTHONPATH", ""),
            "QT_QPA_PLATFORM": "offscreen",
        })
        sock = root / "run" / f"jdlite-agent-{os.getuid()}.sock"
        settings_path = root / "config" / "jdlite" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({
            "download_dir": str(root / "downloads"),
            "show_gui_when_headless": True,
            "notify": False,
            "clipboard_monitor": False,
            "tray_enabled": False,
            "close_to_tray": False,
        }), encoding="utf-8")
        wrapper = (
            "import sys\n"
            "import jdlite.agent_api as agent_api\n"
            "agent_api.gui_is_running = lambda: False\n"
            "import jdlite.agent_cli as cli\n"
            "from PyQt6.QtCore import QTimer\n"
            "orig = cli._create_headless_window\n"
            "def wrapped(api, stop):\n"
            "    window = orig(api, stop)\n"
            "    QTimer.singleShot(250, window.hide)\n"
            "    return window\n"
            "cli._create_headless_window = wrapped\n"
            "sys.exit(cli.agent_main(sys.argv[1:]))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper, "serve"],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )

        def stop_proc() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

        self.addCleanup(stop_proc)
        ping = None
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _out, err = proc.communicate()
                self.fail(f"daemon exited early ({proc.returncode}): {err}")
            try:
                ping = rpc_call("ping", socket_path=sock, timeout=2.0)
                break
            except AgentError as exc:
                if exc.code not in ("connection_error", "timeout"):
                    self.fail(f"unexpected start error: {exc.to_dict()}")
                time.sleep(0.1)
        if ping is None:
            self.fail("daemon with window did not answer ping before the timeout")
        hidden = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _out, err = proc.communicate()
                self.fail(f"daemon exited before hide ({proc.returncode}): {err}")
            status = rpc_call("status", socket_path=sock)
            if status.get("gui_window") and not status.get("gui_open"):
                hidden = status
                break
            time.sleep(0.05)
        self.assertIsNotNone(hidden, "agent window did not hide")
        self.assertTrue(hidden["show_gui_when_headless"])
        self.assertTrue(hidden["gui_window"])
        self.assertFalse(hidden["gui_open"])

        local_file = root / "payload.bin"
        local_file.write_bytes(b"show-window-payload")
        launcher = subprocess.run(
            [sys.executable, "-m", "jdlite", str(local_file)],
            cwd=repo, env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(launcher.returncode, 0, launcher.stderr)
        self.assertIn("shown", launcher.stdout.lower())
        self.assertIn("sent 1 link", launcher.stdout.lower())
        self.assertNotIn("already running", launcher.stdout.lower())
        visible = rpc_call("status", socket_path=sock)
        self.assertTrue(visible["gui_open"])
        self.assertTrue(visible["gui_window"])
        waited = rpc_call("wait", {"target": "grabber", "timeout": 10},
                          socket_path=sock, timeout=15)
        self.assertTrue(waited["reached"], waited)
        self.assertEqual(waited["status"]["grabbed_links"], 1)

        # With the box off, the launcher refuses as before.
        rpc_call("config_set", {"show_gui_when_headless": False},
                 socket_path=sock)
        refused = subprocess.run(
            [sys.executable, "-m", "jdlite"],
            cwd=repo, env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn("already running", refused.stdout.lower())
        self.assertFalse(rpc_call("status", socket_path=sock)["gui_open"])

        self.assertEqual(rpc_call("shutdown", socket_path=sock),
                         {"stopping": True})
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertFalse(sock.exists())
        ready = json.loads(out)
        self.assertTrue(ready["result"]["gui"])

    def test_launcher_shows_hidden_window_during_wait(self):
        root = self.tmp / "show-wait-daemon"
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
        env.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "PYTHONPATH": str(repo) + os.pathsep + env.get("PYTHONPATH", ""),
            "QT_QPA_PLATFORM": "offscreen",
        })
        sock = root / "run" / f"jdlite-agent-{os.getuid()}.sock"
        settings_path = root / "config" / "jdlite" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({
            "download_dir": str(root / "downloads"),
            "show_gui_when_headless": True,
            "notify": False,
            "clipboard_monitor": False,
            "tray_enabled": False,
            "close_to_tray": False,
        }), encoding="utf-8")
        wrapper = (
            "import sys\n"
            "import jdlite.agent_api as agent_api\n"
            "agent_api.gui_is_running = lambda: False\n"
            "import jdlite.agent_cli as cli\n"
            "from PyQt6.QtCore import QTimer\n"
            "orig = cli._create_headless_window\n"
            "def wrapped(api, stop):\n"
            "    window = orig(api, stop)\n"
            "    QTimer.singleShot(250, window.hide)\n"
            "    return window\n"
            "cli._create_headless_window = wrapped\n"
            "sys.exit(cli.agent_main(sys.argv[1:]))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper, "serve"],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )

        def stop_proc() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

        self.addCleanup(stop_proc)
        ping = None
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _out, err = proc.communicate()
                self.fail(f"daemon exited early ({proc.returncode}): {err}")
            try:
                ping = rpc_call("ping", socket_path=sock, timeout=2.0)
                break
            except AgentError as exc:
                if exc.code not in ("connection_error", "timeout"):
                    self.fail(f"unexpected start error: {exc.to_dict()}")
                time.sleep(0.1)
        if ping is None:
            self.fail("daemon with window did not answer ping before the timeout")
        hidden = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _out, err = proc.communicate()
                self.fail(f"daemon exited before hide ({proc.returncode}): {err}")
            status = rpc_call("status", socket_path=sock, timeout=3.0)
            if status.get("gui_window") and not status.get("gui_open"):
                hidden = status
                break
            time.sleep(0.05)
        self.assertIsNotNone(hidden, "agent window did not hide")

        with LocalServer(b"waiting-payload") as server:
            grabbed = rpc_call("grab", {"urls": [server.url("/wait.bin")]},
                               socket_path=sock)
            self.assertEqual(grabbed["queued"], 1)
            expected = rpc_call("wait", {"target": "grabber", "timeout": 10},
                                socket_path=sock, timeout=15)
            self.assertTrue(expected["reached"], expected)
        listed = rpc_call("grabber_list", socket_path=sock)
        uid = listed["packages"][0]["links"][0]["uid"]
        moved = rpc_call("move_to_downloads",
                         {"uids": [uid], "start": False}, socket_path=sock)
        self.assertEqual(moved["moved"], 1)
        self.assertEqual(moved["added"], 1)
        self.assertFalse(moved["started"])
        self.assertEqual(moved["status"]["pending"], 1)

        wait_out: dict = {}

        def run_wait() -> None:
            try:
                wait_out["result"] = rpc_call(
                    "wait", {"target": "downloads", "timeout": 8},
                    socket_path=sock, timeout=15)
            except AgentError as exc:
                wait_out["error"] = exc

        waiter = threading.Thread(target=run_wait, daemon=True)
        waiter.start()
        time.sleep(0.5)
        self.assertTrue(waiter.is_alive(),
                        f"wait ended before the launcher ran: {wait_out!r}")

        wait_file = root / "during-wait.bin"
        wait_file.write_bytes(b"during-wait-payload")
        started = time.monotonic()
        launcher = subprocess.run(
            [sys.executable, "-m", "jdlite", str(wait_file)],
            cwd=repo, env=env, capture_output=True, text=True, timeout=10,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(launcher.returncode, 0, launcher.stderr)
        self.assertIn("shown", launcher.stdout.lower())
        self.assertIn("sent 1 link", launcher.stdout.lower())
        self.assertNotIn("already running", launcher.stdout.lower())
        self.assertLess(elapsed, 5.0)
        visible = rpc_call("status", socket_path=sock, timeout=3.0)
        self.assertTrue(visible["gui_open"])
        self.assertTrue(visible["gui_window"])
        forwarded = None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.assertTrue(waiter.is_alive(),
                            "wait ended before the launcher checks finished")
            status = rpc_call("status", socket_path=sock, timeout=3.0)
            if status["gui_open"] and status["grabbed_links"] == 1:
                forwarded = status
                break
            time.sleep(0.05)
        self.assertIsNotNone(forwarded, "link was not forwarded during wait")
        self.assertTrue(waiter.is_alive(),
                        "wait ended before the window was shown")

        self.assertEqual(rpc_call("shutdown", socket_path=sock, timeout=5),
                         {"stopping": True})
        waiter.join(timeout=10)
        self.assertFalse(waiter.is_alive())
        self.assertNotIn("error", wait_out)
        self.assertTrue(wait_out["result"]["stopped"])
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertFalse(sock.exists())
        ready = json.loads(out)
        self.assertTrue(ready["result"]["gui"])

    def test_launcher_shows_hidden_window_on_custom_socket(self):
        root = self.tmp / "custom-socket-daemon"
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
        env.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "PYTHONPATH": str(repo) + os.pathsep + env.get("PYTHONPATH", ""),
            "QT_QPA_PLATFORM": "offscreen",
        })
        sock = root / "custom.sock"
        default_sock = root / "run" / f"jdlite-agent-{os.getuid()}.sock"
        trigger = root / "hide-window"
        record_path = root / "config" / "jdlite" / "agent-socket"
        settings_path = root / "config" / "jdlite" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({
            "download_dir": str(root / "downloads"),
            "show_gui_when_headless": True,
            "notify": False,
            "clipboard_monitor": False,
            "tray_enabled": False,
            "close_to_tray": False,
        }), encoding="utf-8")
        wrapper = (
            "import sys\n"
            "from pathlib import Path\n"
            "import jdlite.agent_api as agent_api\n"
            "agent_api.gui_is_running = lambda: False\n"
            "import jdlite.agent_cli as cli\n"
            "from PyQt6.QtCore import QTimer\n"
            f"trigger = Path({str(trigger)!r})\n"
            "orig = cli._create_headless_window\n"
            "def wrapped(api, stop):\n"
            "    window = orig(api, stop)\n"
            "    def poll():\n"
            "        if trigger.exists():\n"
            "            try:\n"
            "                trigger.unlink()\n"
            "            except OSError:\n"
            "                pass\n"
            "            window.hide()\n"
            "    timer = QTimer(window)\n"
            "    timer.timeout.connect(poll)\n"
            "    timer.start(25)\n"
            "    window._test_hide_timer = timer\n"
            "    return window\n"
            "cli._create_headless_window = wrapped\n"
            "sys.exit(cli.agent_main(sys.argv[1:]))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper, "serve", "--socket", str(sock)],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )

        def stop_proc() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

        self.addCleanup(stop_proc)
        ping = None
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _out, err = proc.communicate()
                self.fail(f"daemon exited early ({proc.returncode}): {err}")
            try:
                ping = rpc_call("ping", socket_path=sock, timeout=2.0)
                break
            except AgentError as exc:
                if exc.code not in ("connection_error", "timeout"):
                    self.fail(f"unexpected start error: {exc.to_dict()}")
                time.sleep(0.1)
        if ping is None:
            self.fail("custom-socket daemon did not answer ping before the timeout")
        self.assertFalse(default_sock.exists())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not record_path.exists():
            time.sleep(0.05)
        self.assertTrue(record_path.exists(), "daemon did not record its socket")
        initial = rpc_call("status", socket_path=sock, timeout=3.0)
        self.assertTrue(initial["gui_window"])
        self.assertTrue(initial["gui_open"])

        def hide_and_wait() -> dict:
            trigger.write_text("hide", encoding="utf-8")
            hidden = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    _out, err = proc.communicate()
                    self.fail(f"daemon exited before hide ({proc.returncode}): {err}")
                status = rpc_call("status", socket_path=sock, timeout=3.0)
                if status["gui_window"] and not status["gui_open"]:
                    hidden = status
                    break
                time.sleep(0.05)
            self.assertIsNotNone(hidden, "custom-socket agent window did not hide")
            return hidden

        def wait_for_grabber() -> dict:
            waited = rpc_call("wait", {"target": "grabber", "timeout": 10},
                              socket_path=sock, timeout=15)
            self.assertTrue(waited["reached"], waited)
            return waited

        # A plain `jdlite` discovers the custom socket through the daemon
        # record, shows the hidden window, and forwards a link argument.
        hide_and_wait()
        first_file = root / "first.bin"
        first_file.write_bytes(b"first-payload")
        plain = subprocess.run(
            [sys.executable, "-m", "jdlite", str(first_file)],
            cwd=repo, env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("shown", plain.stdout.lower())
        self.assertIn("sent 1 link", plain.stdout.lower())
        self.assertNotIn("already running", plain.stdout.lower())
        visible = rpc_call("status", socket_path=sock, timeout=3.0)
        self.assertTrue(visible["gui_open"])
        self.assertTrue(visible["gui_window"])
        self.assertEqual(wait_for_grabber()["status"]["grabbed_links"], 1)
        rpc_call("clear_grabber", socket_path=sock)

        # An explicit `jdlite --socket PATH` also reveals it and forwards links.
        hide_and_wait()
        second_file = root / "second.bin"
        second_file.write_bytes(b"second-payload")
        explicit = subprocess.run(
            [sys.executable, "-m", "jdlite", "--socket", str(sock),
             str(second_file)],
            cwd=repo, env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertIn("shown", explicit.stdout.lower())
        self.assertIn("sent 1 link", explicit.stdout.lower())
        visible = rpc_call("status", socket_path=sock, timeout=3.0)
        self.assertTrue(visible["gui_open"])
        self.assertEqual(wait_for_grabber()["status"]["grabbed_links"], 1)
        listed = rpc_call("grabber_list", socket_path=sock)
        self.assertEqual(listed["packages"][0]["links"][0]["name"],
                         "second.bin")

        # With the box off, both launcher forms refuse as before.
        rpc_call("config_set", {"show_gui_when_headless": False},
                 socket_path=sock)
        self.assertFalse(rpc_call("status", socket_path=sock)["gui_open"])
        for argv in (["--socket", str(sock)], []):
            refused = subprocess.run(
                [sys.executable, "-m", "jdlite", *argv],
                cwd=repo, env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(refused.returncode, 1, refused.stdout)
            self.assertIn("already running", refused.stdout.lower())
            self.assertIn("--socket", refused.stdout)

        self.assertEqual(rpc_call("shutdown", socket_path=sock),
                         {"stopping": True})
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertFalse(sock.exists())
        self.assertFalse(record_path.exists())
        ready = json.loads(out)
        self.assertTrue(ready["result"]["gui"])
        self.assertEqual(ready["result"]["listening"], str(sock))

    def test_active_agent_socket_ignores_missing_recorded_socket(self):
        from jdlite.agent_api import (
            active_agent_socket,
            forget_agent_socket,
            recorded_agent_socket,
            remember_agent_socket,
        )

        fake = self.tmp / "missing-agent.sock"
        remember_agent_socket(fake)
        self.assertEqual(recorded_agent_socket(), fake)
        self.assertIsNone(active_agent_socket())
        self.assertIsNone(active_agent_socket(fake))
        forget_agent_socket(fake)
        self.assertIsNone(recorded_agent_socket())

    def test_daemon_window_quit_stops_agent(self):
        root = self.tmp / "quit-daemon"
        sock = self.tmp / "quit.sock"
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
        env.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "PYTHONPATH": str(repo) + os.pathsep + env.get("PYTHONPATH", ""),
            "QT_QPA_PLATFORM": "offscreen",
        })
        settings_path = root / "config" / "jdlite" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({
            "download_dir": str(root / "downloads"),
            "show_gui_when_headless": True,
            "notify": False,
            "clipboard_monitor": False,
            "tray_enabled": False,
            "close_to_tray": False,
        }), encoding="utf-8")
        wrapper = (
            "import sys\n"
            "import jdlite.agent_api as agent_api\n"
            "agent_api.gui_is_running = lambda: False\n"
            "import jdlite.agent_cli as cli\n"
            "from PyQt6.QtCore import QTimer\n"
            "orig = cli._create_headless_window\n"
            "def wrapped(api, stop):\n"
            "    window = orig(api, stop)\n"
            "    QTimer.singleShot(250, window._quit)\n"
            "    return window\n"
            "cli._create_headless_window = wrapped\n"
            "sys.exit(cli.agent_main(sys.argv[1:]))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper, "serve", "--socket", str(sock)],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )

        def stop_proc() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

        self.addCleanup(stop_proc)
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertFalse(sock.exists())
        ready = json.loads(out)
        self.assertTrue(ready["ok"])
        self.assertTrue(ready["result"]["gui"])
        with mock.patch.dict(os.environ,
                             {"XDG_CONFIG_HOME": str(root / "config")}):
            self.assertFalse(agent_lock_held())

    def test_daemon_reports_missing_display_when_window_setting_is_on(self):
        root = self.tmp / "no-display"
        sock = self.tmp / "no-display.sock"
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
            env.pop(key, None)
        env.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "PYTHONPATH": str(repo) + os.pathsep + env.get("PYTHONPATH", ""),
        })
        settings_path = root / "config" / "jdlite" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({
            "download_dir": str(root / "downloads"),
            "show_gui_when_headless": True,
        }), encoding="utf-8")
        wrapper = (
            "import sys\n"
            "import jdlite.agent_api as api\n"
            "api.gui_is_running = lambda: False\n"
            "from jdlite.agent_cli import agent_main\n"
            "sys.exit(agent_main(sys.argv[1:]))\n"
        )
        run = subprocess.run(
            [sys.executable, "-c", wrapper, "serve", "--socket", str(sock)],
            cwd=repo, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(run.returncode, 1)
        lines = [line for line in run.stderr.splitlines()
                 if line.strip().startswith("{")]
        self.assertTrue(lines, run.stderr)
        payload = json.loads(lines[-1])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "gui_unavailable")
        self.assertFalse(sock.exists())
        with mock.patch.dict(os.environ,
                             {"XDG_CONFIG_HOME": str(root / "config")}):
            self.assertFalse(agent_lock_held())

    def test_direct_api_keeps_qt_core_alive_without_display(self):
        root = self.tmp / "direct"
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
            env.pop(key, None)
        env.update({
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "PYTHONPATH": str(repo) + os.pathsep + env.get("PYTHONPATH", ""),
        })
        code = (
            "import json, sys, time\n"
            "from jdlite.agent_api import AgentAPI\n"
            "from jdlite.config import Settings\n"
            "from PyQt6.QtCore import QCoreApplication, QTimer\n"
            "api = AgentAPI(settings=Settings(download_dir=sys.argv[1], "
            "notify=False, clipboard_monitor=False))\n"
            "try:\n"
            "    fired = []\n"
            "    timer = QTimer()\n"
            "    timer.setSingleShot(True)\n"
            "    timer.timeout.connect(lambda: fired.append(True))\n"
            "    timer.start(20)\n"
            "    deadline = time.monotonic() + 1.0\n"
            "    while time.monotonic() < deadline and not fired:\n"
            "        api.pump(0.01)\n"
            "    print(json.dumps({'qt': QCoreApplication.instance() is not None, "
            "'fired': bool(fired)}))\n"
            "finally:\n"
            "    api.close()\n"
        )
        run = subprocess.run(
            [sys.executable, "-c", code, str(root / "downloads")],
            cwd=repo, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertTrue(result["qt"])
        self.assertTrue(result["fired"])

    def test_app_main_routes_agent_commands(self):
        from jdlite.app import main as app_main

        out = io.StringIO()
        with redirect_stdout(out):
            code = app_main(["agent", "methods"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIn("grab", payload["result"]["methods"])
        self.assertEqual(payload["result"]["aliases"]["report_failure"],
                         "log_report")


if __name__ == "__main__":
    unittest.main(verbosity=2)
