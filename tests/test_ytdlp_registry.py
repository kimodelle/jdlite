"""Tests for the yt-dlp extractor inventory used by link recognition."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from jdlite.ytdlp_registry import ExtractorRegistry  # noqa: E402


def _module_available() -> bool:
    try:
        import yt_dlp  # noqa: F401
    except Exception:
        return False
    return True


def _unavailable():
    raise ImportError("yt-dlp Python package is not installed")


def _make_binary(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


class RegistryTest(unittest.TestCase):
    @unittest.skipUnless(_module_available(),
                         "yt-dlp Python package is not installed")
    def test_inventory_counts_the_full_extractor_set(self):
        registry = ExtractorRegistry()
        inventory = registry.inventory()
        self.assertEqual(inventory.source, "python")
        self.assertTrue(inventory.version, "yt-dlp version was not reported")
        self.assertGreaterEqual(inventory.site, 1500,
                                "the site extractor set is unexpectedly small")
        self.assertEqual(inventory.total, inventory.site + 1,
                         "only Generic should be excluded from site extractors")

    @unittest.skipUnless(_module_available(),
                         "yt-dlp Python package is not installed")
    def test_urls_are_matched_by_the_site_extractors(self):
        registry = ExtractorRegistry()
        self.assertEqual(registry.match("https://vimeo.com/123456"), "Vimeo")
        self.assertEqual(
            registry.match("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            "Youtube")
        self.assertIsNone(registry.match("https://example.com/no/media/here"))
        self.assertIsNone(registry.match("not a url"))

    def test_cli_inventory_is_used_when_the_python_package_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = _make_binary(Path(tmp) / "yt-dlp", """#!/usr/bin/env python3
import sys
if "--list-extractors" in sys.argv:
    print("Alpha")
    print("Beta")
    print("generic")
elif "--version" in sys.argv:
    print("2026.01.01")
""")
            registry = ExtractorRegistry(module_loader=_unavailable)
            inventory = registry.inventory(str(binary))
            self.assertEqual(inventory.source, "cli")
            self.assertEqual(inventory.site, 2)
            self.assertEqual(inventory.total, 3)
            self.assertEqual(inventory.version, "2026.01.01")
            self.assertIsNone(registry.match("https://vimeo.com/1"),
                              "URL matching cannot be promised without the package")
            self.assertEqual(registry.inventory(str(binary)), inventory,
                             "the CLI inventory should be cached")


if __name__ == "__main__":
    unittest.main()
