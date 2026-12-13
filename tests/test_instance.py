"""Single-instance socket: a second launch forwards links to the running app."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="jdlite-instance-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(TMP / "cache"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent  # noqa: E402
from PyQt6.QtNetwork import QLocalSocket  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from jdlite.app import InstanceServer  # noqa: E402


class InstanceServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _name(self) -> str:
        return f"jdlite-test-{os.getpid()}-{time.monotonic_ns()}"

    def _flush_events(self) -> None:
        # The accepted sockets are Qt children of the listener; destroy their
        # wrappers while the application is still alive.
        self.app.processEvents()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def _wait_for_buffer(self, server: InstanceServer) -> None:
        deadline = time.time() + 2
        while time.time() < deadline and not any(server._buffers.values()):
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(any(server._buffers.values()),
                        "the first fragment was not buffered")

    def _server(self, received: list[str]) -> InstanceServer:
        server = InstanceServer(received.extend, name=self._name())
        self.assertTrue(server.listen())
        self.addCleanup(self._flush_events)
        self.addCleanup(server.stop)
        return server

    def _client(self, server: InstanceServer) -> QLocalSocket:
        client = QLocalSocket()
        self.addCleanup(client.deleteLater)
        self.addCleanup(client.abort)
        client.connectToServer(server.name)
        self.assertTrue(client.waitForConnected(1000))
        return client

    def test_forward_links(self):
        received: list[str] = []
        server = self._server(received)
        sender = InstanceServer(lambda urls: None, name=server.name)
        self.assertTrue(sender.notify_running(["https://example.com/a.zip",
                                               "https://example.com/b.zip"]))
        deadline = time.time() + 5
        while time.time() < deadline and len(received) < 2:
            self.app.processEvents()
            time.sleep(0.02)
        self.assertEqual(received, ["https://example.com/a.zip",
                                    "https://example.com/b.zip"])

        received.clear()
        self.assertTrue(sender.notify_running([]))
        deadline = time.time() + 5
        while time.time() < deadline and not received:
            self.app.processEvents()
            time.sleep(0.02)
        self.assertEqual(received, ["__show__"])

    def test_fragmented_message_is_kept_whole(self):
        received: list[str] = []
        server = self._server(received)
        client = self._client(server)
        client.write(b"https://example.com/very-long-")
        client.flush()
        self._wait_for_buffer(server)
        self.assertEqual(received, [])

        client.write(b"name.bin\nhttps://example.com/second.bin")
        client.flush()
        client.disconnectFromServer()
        deadline = time.time() + 5
        while time.time() < deadline and len(received) < 2:
            self.app.processEvents()
            time.sleep(0.02)
        self.assertEqual(received, ["https://example.com/very-long-name.bin",
                                    "https://example.com/second.bin"])

    def test_oversized_message_is_dropped(self):
        received: list[str] = []
        server = self._server(received)
        server._max_message = 32
        client = self._client(server)
        client.write(b"x" * 64)
        client.flush()
        for _ in range(30):
            self.app.processEvents()
            time.sleep(0.01)
        self.assertEqual(received, [])
        self.assertEqual(server._buffers, {})

    def test_stop_does_not_deliver_a_partial_message(self):
        received: list[str] = []
        server = self._server(received)
        client = self._client(server)
        client.write(b"https://example.com/partial-")
        client.flush()
        self._wait_for_buffer(server)

        server.stop()
        for _ in range(20):
            self.app.processEvents()
            time.sleep(0.01)
        self.assertEqual(received, [])
        self.assertEqual(server._buffers, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
