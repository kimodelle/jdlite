"""The real tray menu widget and its action wiring, without a tray host."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="jdlite-tray-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(TMP / "cache"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.tray import Tray  # noqa: E402


class TrayMenuTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _tray(self) -> Tray:
        tray = Tray(apply_theme(self.app, "dark"))
        self.addCleanup(tray.deleteLater)
        return tray

    def test_menu_actions_emit_their_signals(self):
        tray = self._tray()
        menu = tray.contextMenu()
        self.assertIsNotNone(menu)
        self.assertEqual(
            [action.text() for action in menu.actions()],
            ["Show window", "", "Start downloads", "Pause downloads", "",
             "Clipboard monitor", "Settings…", "", "Quit JDLite"],
        )

        hits: list[str] = []
        tray.showRequested.connect(lambda: hits.append("show"))
        tray.startRequested.connect(lambda: hits.append("start"))
        tray.pauseRequested.connect(lambda: hits.append("pause"))
        tray.settingsRequested.connect(lambda: hits.append("settings"))
        tray.quitRequested.connect(lambda: hits.append("quit"))
        for action, expected in (
            (tray.act_show, "show"),
            (tray.act_start, "start"),
            (tray.act_pause, "pause"),
            (tray.act_settings, "settings"),
            (tray.act_quit, "quit"),
        ):
            action.trigger()
            self.assertEqual(hits[-1], expected)
        self.assertEqual(hits, ["show", "start", "pause", "settings", "quit"])

    def test_clipboard_state_and_tooltip(self):
        tray = self._tray()
        changes: list[bool] = []
        tray.clipboardToggled.connect(changes.append)
        self.assertTrue(tray.act_clipboard.isChecked())

        tray.act_clipboard.trigger()
        self.assertFalse(tray.act_clipboard.isChecked())
        self.assertEqual(changes, [False])

        tray.set_clipboard(True)
        self.assertTrue(tray.act_clipboard.isChecked())
        self.assertEqual(changes, [False], "programmatic sync must not re-emit")

        tray.update_status(2048.0, 2, 3)
        self.assertIn("2 active", tray.toolTip())
        tray.update_status(0.0, 0, 4)
        self.assertIn("4 pending", tray.toolTip())
        tray.update_status(0.0, 0, 0)
        self.assertIn("idle", tray.toolTip())


if __name__ == "__main__":
    unittest.main(verbosity=2)
