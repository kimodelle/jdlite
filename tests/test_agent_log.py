"""Structured failure log for agents, tools and plugins."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = Path(tempfile.mkdtemp(prefix="jdlite-agent-log-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))

from jdlite.agent_log import (  # noqa: E402
    LOG_FILE,
    AgentLog,
    default_agent_log,
    report_failure,
    report_plugin_failure,
    report_tool_failure,
)
from jdlite.config import log_dir  # noqa: E402


class AgentLogTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jdlite-agent-log-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.path = self.tmp / LOG_FILE
        self.log = AgentLog(self.path)

    def test_tool_failure_is_persisted_owner_only(self):
        record = self.log.report_tool_failure(
            "link_checker", "timeout while reading page", code="timeout",
            details={"url": "https://example.test/a", "seconds": 20},
            link_uid="abc123",
        )
        self.assertEqual(record["origin"], "tool")
        self.assertEqual(record["tool"], "link_checker")
        self.assertEqual(record["plugin"], "")
        self.assertEqual(record["level"], "error")
        self.assertEqual(record["code"], "timeout")
        self.assertEqual(record["link_uid"], "abc123")
        self.assertGreater(record["timestamp"], 0)
        self.assertTrue(record["time"].endswith("Z"))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        stored = json.loads(lines[0])
        self.assertEqual(stored, record)
        self.assertIsNone(self.log.query()[0]["details"].get("missing"))

    def test_plugin_failure_and_origin_inference(self):
        plugin_record = self.log.report_plugin_failure(
            "exload", "captcha parser failed", code="parse_failed",
            level="warning", details={"stage": "download2"},
        )
        self.assertEqual(plugin_record["origin"], "plugin")
        self.assertEqual(plugin_record["plugin"], "exload")
        self.assertEqual(plugin_record["level"], "warning")

        both = self.log.report("both named", tool="helper", plugin="exload")
        self.assertEqual(both["origin"], "plugin")
        self.assertEqual(both["tool"], "helper")
        self.assertEqual(both["plugin"], "exload")

        tool_only = self.log.report("tool only", tool="helper")
        self.assertEqual(tool_only["origin"], "tool")
        agent_only = self.log.report("agent only")
        self.assertEqual(agent_only["origin"], "agent")
        app_only = self.log.report("app only", origin="app", code="app_error")
        self.assertEqual(app_only["origin"], "app")
        plugin_messages = [item["message"]
                           for item in self.log.query(plugin="exload")]
        self.assertEqual(plugin_messages,
                         ["captcha parser failed", "both named"])

    def test_module_level_helpers_use_the_default_log(self):
        record = report_failure(
            "formatter failed", tool="make-report", code="fmt_error",
            details={"line": 4},
        )
        self.assertEqual(record["origin"], "tool")
        self.assertEqual(default_agent_log().path.name, LOG_FILE)
        self.assertEqual(default_agent_log().path, log_dir() / LOG_FILE)
        self.assertIsNotNone(
            next((item for item in default_agent_log().query(tool="make-report")
                  if item["id"] == record["id"]), None))

        plugin_record = report_plugin_failure("takefile", "page changed",
                                              code="layout_changed")
        self.assertEqual(plugin_record["origin"], "plugin")
        self.assertEqual(plugin_record["plugin"], "takefile")
        tool_record = report_tool_failure("cli", "bad flag", level="warning",
                                          code="bad_flag")
        self.assertEqual(tool_record["origin"], "tool")
        self.assertEqual(tool_record["level"], "warning")

    def test_secret_like_detail_keys_are_redacted_and_bounded(self):
        details = {
            "password": "super-secret-password",
            "api_token": "super-secret-token",
            "Cookie": "session=super-secret-cookie",
            "Authorization": "Bearer super-secret-bearer",
            "nested": {
                "secret_value": "super-secret-nested",
                "safe": [1, "x" * 3000],
                "long_list": list(range(80)),
            },
            "deep": {"a": {"b": {"c": {"d": {"e": {"f": "too deep"}}}}}},
            "object": object(),
            "bytes": b"raw-bytes",
        }
        record = self.log.report("request failed", details=details,
                                 code="request_failed")
        cleaned = record["details"]
        for key in ("password", "api_token", "Cookie", "Authorization"):
            self.assertEqual(cleaned[key], "[redacted]", key)
        self.assertEqual(cleaned["nested"]["secret_value"], "[redacted]")
        self.assertEqual(len(cleaned["nested"]["safe"][1]), 2000)
        self.assertEqual(len(cleaned["nested"]["long_list"]), 51)
        self.assertEqual(cleaned["nested"]["long_list"][-1], "[truncated]")
        self.assertEqual(cleaned["deep"]["a"]["b"]["c"]["d"]["e"],
                         "[truncated]")
        self.assertIsInstance(cleaned["object"], str)
        self.assertEqual(cleaned["bytes"], "raw-bytes")
        raw = self.path.read_text(encoding="utf-8")
        for secret in ("super-secret-password", "super-secret-token",
                       "super-secret-cookie", "super-secret-bearer",
                       "super-secret-nested", "too deep"):
            self.assertNotIn(secret, raw)

    def test_query_filters_time_and_order(self):
        times = iter([1000.0, 2000.0, 3000.0, 4000.0])
        with mock.patch("jdlite.agent_log.time.time",
                        side_effect=lambda: next(times)):
            self.log.report("one", level="error", origin="app", code="c1")
            self.log.report("two", level="warning", origin="tool", tool="t1",
                            code="c2")
            self.log.report("three", level="error", origin="plugin",
                            plugin="p1", code="c3")
            self.log.report("four", level="error", origin="tool", tool="t1",
                            plugin="p1", code="c2")

        def messages(**filters):
            return [record["message"] for record in self.log.query(**filters)]

        self.assertEqual(messages(), ["one", "two", "three", "four"])
        self.assertEqual(messages(level="error"), ["one", "three", "four"])
        self.assertEqual(messages(level="WARNING"), ["two"])
        self.assertEqual(messages(tool="t1"), ["two", "four"])
        self.assertEqual(messages(plugin="p1"), ["three", "four"])
        self.assertEqual(messages(code="c2"), ["two", "four"])
        self.assertEqual(messages(since=2500), ["three", "four"])
        self.assertEqual(messages(since=3000.0), ["three", "four"])
        self.assertEqual(messages(limit=2), ["three", "four"])
        self.assertEqual(messages(level="error", tool="t1"), ["four"])
        self.assertEqual(messages(level="error", plugin="p1", code="c2"),
                         ["four"])
        self.assertEqual(messages(tool="missing"), [])
        self.assertEqual(messages(since=5000), [])
        with self.assertRaises(ValueError):
            self.log.query(level="bogus")
        with self.assertRaises(ValueError):
            self.log.query(limit=0)
        with self.assertRaises(ValueError):
            self.log.query(limit=True)
        with self.assertRaises(ValueError):
            self.log.query(since="yesterday")
        with self.assertRaises(ValueError):
            self.log.query(since=float("nan"))

    def test_rotation_keeps_bounded_files_and_skips_bad_lines(self):
        probe_path = self.tmp / "probe.jsonl"
        AgentLog(probe_path).report("x" * 200, code="rotation_probe")
        record_size = probe_path.stat().st_size
        max_bytes = record_size * 3 + 10
        log = AgentLog(self.path, max_bytes=max_bytes, backup_count=2)
        for index in range(10):
            log.report(f"rotation {index} " + "x" * 200, code="rotation")
        files = log._files_newest_first()
        self.assertTrue(files[0].exists())
        self.assertTrue(files[1].exists())
        self.assertTrue(files[2].exists())
        self.assertFalse(self.path.with_name(f"{self.path.name}.3").exists())
        for path in files:
            self.assertLessEqual(path.stat().st_size, max_bytes)
        records = log.query(limit=100)
        self.assertGreaterEqual(len(records), 4)
        self.assertLessEqual(len(records), 9)
        self.assertTrue(records[-1]["message"].startswith("rotation 9 "))
        self.assertTrue(all(record["code"] == "rotation" for record in records))
        # A torn line from an earlier crash must not hide later records.
        with open(files[1], "a", encoding="utf-8") as handle:
            handle.write('{"broken": \n')
        again = log.query(limit=100)
        self.assertEqual(len(again), len(records))
        self.assertTrue(again[-1]["message"].startswith("rotation 9 "))

    def test_clear_removes_current_and_rotated_files(self):
        probe_path = self.tmp / "probe-clear.jsonl"
        AgentLog(probe_path).report("x" * 100, code="probe")
        size = probe_path.stat().st_size
        log = AgentLog(self.path, max_bytes=size + 10, backup_count=2)
        for index in range(4):
            log.report(f"clear me {index} " + "x" * 100, code="clear")
        self.assertTrue(self.path.exists())
        self.assertTrue(self.path.with_name(f"{self.path.name}.1").exists())
        removed = log.clear()
        self.assertGreaterEqual(removed, 2)
        self.assertFalse(self.path.exists())
        self.assertEqual(log.query(), [])
        self.assertEqual(log.clear(), 0)

    def test_validation_and_truncation(self):
        with self.assertRaises(ValueError):
            self.log.report("")
        with self.assertRaises(ValueError):
            self.log.report("   ")
        with self.assertRaises(ValueError):
            self.log.report("bad level", level="fatal-ish")
        with self.assertRaises(ValueError):
            self.log.report("bad origin", origin="robot")

        record = self.log.report(
            "y" * 9000, level="WARN", origin="", tool="t" * 200,
            code="c" * 200, link_uid="u" * 200,
        )
        self.assertEqual(record["level"], "warning")
        self.assertEqual(record["origin"], "tool")
        self.assertEqual(len(record["message"]), 8000)
        self.assertEqual(len(record["tool"]), 120)
        self.assertEqual(len(record["code"]), 80)
        self.assertEqual(len(record["link_uid"]), 80)


if __name__ == "__main__":
    unittest.main(verbosity=2)
