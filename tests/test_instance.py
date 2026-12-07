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
from PyQt6.QtWidgets import QApplication  # noqa: E402

from jdlite.app import InstanceServer  # noqa: E402


class InstanceServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_forward_links(self):
        received: list[str] = []
        server = InstanceServer(received.extend)
        self.assertTrue(server.listen())
        try:
            sender = InstanceServer(lambda urls: None)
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
        finally:
            server.stop()
            # The accepted sockets are Qt children of the listener; destroy
            # their wrappers while the application is still alive.
            self.app.processEvents()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
