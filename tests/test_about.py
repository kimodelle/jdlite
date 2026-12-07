"""The About box credits the author and names the project that inspired JDLite."""
from __future__ import annotations

import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from jdlite import APP_AUTHOR, APP_TITLE, APP_VERSION  # noqa: E402
from jdlite.about import about_html  # noqa: E402
from jdlite.config import APP_INSPIRATION  # noqa: E402
from jdlite.ui.mainwindow import MainWindow  # noqa: E402


class AboutTest(unittest.TestCase):
    def test_notes_credit_kimodelle_and_jdownloader(self):
        html = about_html()
        self.assertIn(f"{APP_TITLE} {APP_VERSION}", html)
        self.assertIn("Created by kimodelle.", html)
        self.assertIn("Inspired by JDownloader.", html)
        self.assertEqual(APP_AUTHOR, "kimodelle")
        self.assertEqual(APP_INSPIRATION, "JDownloader")

    def test_help_about_action_shows_the_notes(self):
        with mock.patch("jdlite.ui.mainwindow.QMessageBox.about") as box:
            MainWindow._about(mock.Mock())
        box.assert_called_once()
        args = box.call_args.args
        self.assertEqual(args[1], f"About {APP_TITLE}")
        self.assertEqual(args[2], about_html())


if __name__ == "__main__":
    unittest.main(verbosity=2)
