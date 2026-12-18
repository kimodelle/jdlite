"""Tests for the asynchronous, self-healing clipboard source."""
from __future__ import annotations

import time
import unittest
from unittest import mock

from PyQt6.QtWidgets import QApplication

from jdlite.clipboardsource import ClipboardSource, KlipperClient


class FakeSignal:
    def __init__(self) -> None:
        self.callbacks = []

    def connect(self, callback) -> None:
        self.callbacks.append(callback)

    def emit(self) -> None:
        for callback in list(self.callbacks):
            callback()


class FakeBridge:
    def __init__(self) -> None:
        self.valid = True
        self.closed = False
        self.reads = 0
        self.callbacks = []
        self.changed = FakeSignal()

    def is_valid(self) -> bool:
        return self.valid and not self.closed

    def read(self, callback) -> bool:
        if not self.is_valid():
            return False
        self.reads += 1
        self.callbacks.append(callback)
        return True

    def finish(self, text: str) -> None:
        callbacks, self.callbacks = self.callbacks, []
        for callback in callbacks:
            callback(text, "")

    def fail(self, error: str = "org.freedesktop.DBus.Error.NoReply") -> None:
        callbacks, self.callbacks = self.callbacks, []
        for callback in callbacks:
            callback(None, error)

    def close(self) -> None:
        self.closed = True
        self.callbacks.clear()


class ClipboardSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_background_read_is_async(self):
        bridge = FakeBridge()
        source = ClipboardSource(
            enabled=True, bridge_factory=lambda: bridge, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        source.poll()
        self.assertEqual(bridge.reads, 1)
        # The poll returned before any result: no blocking D-Bus call.
        self.assertEqual(received, [])

        bridge.finish("https://example.com/async.zip")
        self.assertEqual(received, ["https://example.com/async.zip"])

    def test_transient_error_rediscovers_and_keeps_monitoring(self):
        first = FakeBridge()
        second = FakeBridge()
        bridges = iter((first, second))
        qt_reader = mock.Mock(return_value="from-qt")
        source = ClipboardSource(
            enabled=True, qt_reader=qt_reader,
            bridge_factory=lambda: next(bridges), rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        source.poll()
        first.fail("org.freedesktop.DBus.Error.NoReply")
        self.assertFalse(source.bridge_available)
        self.assertIn("NoReply", source.last_error)

        source.poll()
        self.assertTrue(source.bridge_available)
        second.finish("https://example.com/recovered.zip")
        self.assertEqual(received, ["https://example.com/recovered.zip"])
        qt_reader.assert_not_called()

    def test_late_klipper_is_discovered_without_app_restart(self):
        bridge = FakeBridge()
        available = False
        factory = mock.Mock(side_effect=lambda: bridge if available else None)
        source = ClipboardSource(
            enabled=True, bridge_factory=factory, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        # Startup now has no bridge to read. The first text a later bridge
        # returns is the pre-launch clipboard, not a new copy.
        startup = []
        source.request_text(startup.append, allow_qt=False)
        self.assertEqual(startup, [""])
        source.poll()
        self.assertIsNone(source._bridge)
        available = True
        for _ in range(3):
            source.poll()
        self.assertTrue(source.bridge_available)
        self.assertGreaterEqual(bridge.reads, 1)

        bridge.finish("https://example.com/old-before-launch.zip")
        self.assertEqual(received, [])
        source.poll()
        bridge.finish("https://example.com/late.zip")
        self.assertEqual(received, ["https://example.com/late.zip"])

    def test_manual_request_suppresses_unchanged_background_poll(self):
        bridge = FakeBridge()
        source = ClipboardSource(
            enabled=True, bridge_factory=lambda: bridge, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        manual = []
        source.request_text(manual.append)
        bridge.finish("https://example.com/manual.zip")
        self.assertEqual(manual, ["https://example.com/manual.zip"])
        self.assertEqual(received, [])

        # Analyze/Paste already consumed this text; the next unchanged poll
        # must not analyze or notify a second time.
        source.poll()
        bridge.finish("https://example.com/manual.zip")
        self.assertEqual(received, [])

        source.poll()
        bridge.finish("https://example.com/changed.zip")
        self.assertEqual(received, ["https://example.com/changed.zip"])

    def test_startup_copy_during_read_is_announced_once(self):
        bridge = FakeBridge()
        source = ClipboardSource(
            enabled=True, bridge_factory=lambda: bridge, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        startup = []
        source.request_text(startup.append, allow_qt=False)
        # The user copies while the startup read is still in flight.
        bridge.changed.emit()
        bridge.finish("https://example.com/copied-during-startup.zip")
        self.assertEqual(received, ["https://example.com/copied-during-startup.zip"])
        self.assertEqual(startup, [""])

        source.poll()
        bridge.finish("https://example.com/copied-during-startup.zip")
        self.assertEqual(received, ["https://example.com/copied-during-startup.zip"])

    def test_late_bridge_identical_baseline_reads_do_not_leak(self):
        bridge = FakeBridge()
        available = False
        factory = mock.Mock(side_effect=lambda: bridge if available else None)
        source = ClipboardSource(
            enabled=True, bridge_factory=factory, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        startup = []
        source.request_text(startup.append, allow_qt=False)
        self.assertEqual(startup, [""])
        available = True
        for _ in range(3):
            source.poll()
        self.assertTrue(source.bridge_available)

        # The first late read is the pre-launch clipboard.  Polling returns
        # the same text again before the user copies anything, so it must not
        # be emitted as a new grab.
        bridge.finish("https://example.com/old-before-launch.zip")
        self.assertEqual(received, [])
        source.poll()
        bridge.finish("https://example.com/old-before-launch.zip")
        self.assertEqual(received, [])

        source.poll()
        bridge.finish("https://example.com/new-after-launch.zip")
        self.assertEqual(received, ["https://example.com/new-after-launch.zip"])

    def test_unchanged_background_text_is_emitted_once(self):
        bridge = FakeBridge()
        source = ClipboardSource(
            enabled=True, bridge_factory=lambda: bridge, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        source.poll()
        bridge.finish("https://example.com/same.zip")
        source.poll()
        bridge.finish("https://example.com/same.zip")
        self.assertEqual(received, ["https://example.com/same.zip"])

        source.poll()
        bridge.finish("https://example.com/changed.zip")
        self.assertEqual(received, [
            "https://example.com/same.zip",
            "https://example.com/changed.zip",
        ])

    def test_late_new_copy_is_not_suppressed_as_baseline(self):
        bridge = FakeBridge()
        available = False
        factory = mock.Mock(side_effect=lambda: bridge if available else None)
        source = ClipboardSource(
            enabled=True, bridge_factory=factory, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        # Startup has no bridge, so a late bridge starts with a baseline
        # pending. A Klipper change signal proves the next copy is new.
        source.request_text(lambda _text: None, allow_qt=False)
        available = True
        for _ in range(3):
            source.poll()
        self.assertTrue(source.bridge_available)
        bridge.changed.emit()
        bridge.finish("https://example.com/new-after-late.zip")
        self.assertEqual(received, ["https://example.com/new-after-late.zip"])

    def test_no_bridge_never_reads_qt_in_background(self):
        qt_reader = mock.Mock(return_value="secret")
        active = False
        source = ClipboardSource(
            enabled=True, qt_reader=qt_reader,
            window_active=lambda: active, bridge_factory=lambda: None,
            rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        for _ in range(20):
            source.poll()
        source.qt_changed()
        qt_reader.assert_not_called()
        self.assertEqual(received, [])

        # A hidden startup or background request must not read Qt even though
        # the reader is available; an active explicit action may.
        manual = []
        source.request_text(manual.append, allow_qt=False)
        self.assertEqual(manual, [""])
        source.request_text(manual.append)
        self.assertEqual(manual, ["", ""])
        qt_reader.assert_not_called()
        source.qt_changed()
        qt_reader.assert_not_called()

        active = True
        manual = []
        source.request_text(manual.append)
        self.assertEqual(manual, ["secret"])
        qt_reader.assert_called_once()
        # The Qt signal also fires when the same contents are set again.
        # Paste just consumed this text, so it must not be announced as new.
        source.qt_changed()
        self.assertEqual(received, [])

        # A different text is still announced once; a repeat stays quiet.
        qt_reader.return_value = "new-secret"
        source.qt_changed()
        source.qt_changed()
        self.assertEqual(received, ["new-secret"])

        # Clearing the clipboard must not make a later copy of the same text
        # look old: the next read records the new value.
        qt_reader.return_value = ""
        source.qt_changed()
        self.assertEqual(received, ["new-secret"])
        qt_reader.return_value = "new-secret"
        source.qt_changed()
        self.assertEqual(received, ["new-secret", "new-secret"])

    def test_invalid_bridge_rediscovers(self):
        stale = FakeBridge()
        replacement = FakeBridge()
        bridges = iter((stale, replacement))
        source = ClipboardSource(
            enabled=True, bridge_factory=lambda: next(bridges), rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        source.poll()
        self.assertEqual(stale.reads, 1)
        stale.finish("old")
        stale.valid = False
        self.assertFalse(source.bridge_available)
        source.poll()
        self.assertIsNone(source._bridge)
        source.poll()
        self.assertTrue(source.bridge_available)
        self.assertEqual(replacement.reads, 1)
        received.clear()
        replacement.finish("https://example.com/replaced.zip")
        self.assertEqual(received, ["https://example.com/replaced.zip"])

    def test_explicit_request_and_error_recovery(self):
        bridge = FakeBridge()
        qt_reader = mock.Mock(return_value="from-qt")
        active = False
        source = ClipboardSource(
            enabled=True, qt_reader=qt_reader,
            window_active=lambda: active, bridge_factory=lambda: bridge)
        manual = []
        source.request_text(manual.append)
        self.assertEqual(bridge.reads, 1)
        self.assertEqual(manual, [])
        bridge.fail("org.freedesktop.DBus.Error.Timeout")
        self.assertEqual(manual, [""])
        qt_reader.assert_not_called()
        self.assertFalse(source.bridge_available)

        active = True
        bridge2 = FakeBridge()
        source._bridge_factory = lambda: bridge2
        source.request_text(manual.append)
        bridge2.fail("org.freedesktop.DBus.Error.Timeout")
        self.assertEqual(manual, ["", "from-qt"])
        qt_reader.assert_called_once()
        self.assertFalse(source.bridge_available)

    def test_rearm_allows_one_repeat_after_a_copy_signal(self):
        bridge = FakeBridge()
        source = ClipboardSource(
            enabled=True, bridge_factory=lambda: bridge, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)
        text = "https://example.com/same.zip"

        source.poll()
        bridge.finish(text)
        self.assertEqual(received, [text])

        source.rearm()
        # Polling an untouched clipboard must not re-add the same links.
        source.poll()
        bridge.finish(text)
        self.assertEqual(received, [text])

        # A new copy of the same text fires Klipper's change signal.
        bridge.changed.emit()
        source.poll()
        bridge.finish(text)
        self.assertEqual(received, [text, text])

        # The repeat allowance is used once.
        source.poll()
        bridge.finish(text)
        self.assertEqual(received, [text, text])

    def test_rearm_qt_fallback_allows_one_repeat_copy(self):
        current = {"text": "https://example.com/same-qt.zip"}
        source = ClipboardSource(
            enabled=True, qt_reader=lambda: current["text"],
            window_active=lambda: True, bridge_factory=lambda: None,
            rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)
        text = current["text"]

        source.qt_changed()
        source.qt_changed()
        self.assertEqual(received, [text])

        source.rearm()
        # Qt repeats dataChanged when the same contents are copied again.
        source.qt_changed()
        source.qt_changed()
        self.assertEqual(received, [text, text])

    def test_app_copied_text_is_not_announced(self):
        bridge = FakeBridge()
        source = ClipboardSource(
            enabled=True, bridge_factory=lambda: bridge, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        source.consume("https://example.com/copied-by-app.zip")
        source.poll()
        bridge.finish("https://example.com/copied-by-app.zip")
        self.assertEqual(received, [])

        source.poll()
        bridge.finish("https://example.com/new.zip")
        self.assertEqual(received, ["https://example.com/new.zip"])

    def test_error_fallback_with_inactive_window_keeps_baseline(self):
        bridge = FakeBridge()
        available = False
        factory = mock.Mock(side_effect=lambda: bridge if available else None)
        qt_reader = mock.Mock(return_value="from-qt")
        source = ClipboardSource(
            enabled=True, qt_reader=qt_reader, window_active=lambda: False,
            bridge_factory=factory, rediscover_ticks=1)
        received = []
        source.textAvailable.connect(received.append)

        # Startup without a bridge asks for a baseline and must not read Qt.
        startup = []
        source.request_text(startup.append, allow_qt=False)
        self.assertEqual(startup, [""])
        self.assertTrue(source._needs_baseline)

        available = True
        for _ in range(3):
            source.poll()
        self.assertTrue(source.bridge_available)

        # An explicit request fails while the window is inactive, so there is
        # no Qt fallback.  The pending baseline must survive.
        manual = []
        source.request_text(manual.append)
        bridge.fail("org.freedesktop.DBus.Error.Timeout")
        self.assertEqual(manual, [""])
        qt_reader.assert_not_called()
        self.assertTrue(source._needs_baseline)

        # The recovered bridge's first text is still the pre-launch clipboard.
        replacement = FakeBridge()
        source._bridge_factory = lambda: replacement
        source.poll()
        replacement.finish("https://example.com/pre-launch.zip")
        self.assertEqual(received, [])

    def test_explicit_error_fallback_text_is_not_announced_later(self):
        bridge = FakeBridge()
        qt_reader = mock.Mock(return_value="from-qt")
        source = ClipboardSource(
            enabled=True, qt_reader=qt_reader,
            window_active=lambda: True, bridge_factory=lambda: bridge)
        received = []
        source.textAvailable.connect(received.append)

        manual = []
        source.request_text(manual.append)
        bridge.fail("org.freedesktop.DBus.Error.Timeout")
        self.assertEqual(manual, ["from-qt"])
        self.assertEqual(received, [])

        # The recovered bridge still returns the text that the explicit
        # action already consumed; it must not become an automatic grab.
        replacement = FakeBridge()
        source._bridge_factory = lambda: replacement
        source.poll()
        replacement.finish("from-qt")
        self.assertEqual(received, [])

    def test_klipper_client_real_async_api(self):
        client = KlipperClient(timeout_ms=1000)
        if not client.is_valid():
            self.skipTest("Klipper is not available on this session")
        result = []
        try:
            self.assertTrue(client.read(
                lambda text, error: result.append((text, error))))
            deadline = time.monotonic() + 2.0
            while not result and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.assertTrue(result, "Klipper read did not finish")
            text, error = result[0]
            self.assertFalse(error)
            self.assertIsInstance(text, str)
        finally:
            client.close()

    def test_disable_stops_polling(self):
        bridge = FakeBridge()
        source = ClipboardSource(
            enabled=True, bridge_factory=lambda: bridge, rediscover_ticks=1)
        source.poll()
        self.assertEqual(bridge.reads, 1)
        bridge.finish("url")
        source.set_enabled(False)
        source.poll()
        self.assertEqual(bridge.reads, 1)
        source.set_enabled(True)
        source.poll()
        self.assertEqual(bridge.reads, 2)
        source.stop()
        self.assertFalse(source.bridge_available)


if __name__ == "__main__":
    unittest.main()
