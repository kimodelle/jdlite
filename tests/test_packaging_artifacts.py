"""Check the rebuilt dist packages contain the current launcher and payload."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from jdlite.config import APP_TITLE, APP_VERSION

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"


class RebuiltPackagesTest(unittest.TestCase):
    def test_dist_packages_contain_fixed_launcher_guide_and_requirements(self):
        if not DIST.is_dir():
            self.skipTest("dist/ packages have not been built")
        sums = DIST / "SHA256SUMS"
        self.assertTrue(sums.is_file(), "dist/SHA256SUMS is missing")
        expected = {
            f"jdlite-{APP_VERSION}-1-any.pkg.tar.zst",
            f"jdlite_{APP_VERSION}_all.deb",
            f"jdlite-{APP_VERSION}-1.noarch.rpm",
        }
        listed = {}
        for line in sums.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, name = line.split(None, 1)
            listed[name.strip()] = digest
        self.assertEqual(set(listed), expected)
        for name, digest in listed.items():
            path = DIST / name
            self.assertTrue(path.is_file(), f"missing {path}")
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(actual, digest, f"checksum mismatch for {name}")

        if not shutil.which("dpkg-deb"):
            self.skipTest("dpkg-deb is not installed")
        with tempfile.TemporaryDirectory(prefix="jdlite-package-check-") as tmp:
            root = Path(tmp) / "deb"
            root.mkdir()
            deb = DIST / f"jdlite_{APP_VERSION}_all.deb"
            subprocess.run(
                ["dpkg-deb", "-x", str(deb), str(root)],
                check=True, capture_output=True, text=True, timeout=30,
            )
            wrapper = (root / "usr/bin/jdlite").read_text(encoding="utf-8")
            self.assertIn(
                'exec /usr/bin/python3 -E /usr/lib/jdlite/launch.py "$@"',
                wrapper)
            for rel in ("usr/lib/jdlite", "usr/share/doc/jdlite"):
                self.assertEqual(
                    (root / rel / "requirements.txt").read_bytes(),
                    (ROOT / "requirements.txt").read_bytes(),
                    rel,
                )
                guide = (root / rel / "LLM.md").read_text(encoding="utf-8")
                self.assertIn("PyQt6", guide)
                self.assertIn("Linux Mint", guide)
                self.assertIn("requirements.txt", guide)
            launch = (root / "usr/lib/jdlite/launch.py").read_text(
                encoding="utf-8")
            self.assertIn("PYQT6_MISSING_HINT", launch)
            self.assertIn("is_pyqt6_import_error", launch)
            config = (root / "usr/lib/jdlite/jdlite/config.py").read_text(
                encoding="utf-8")
            self.assertIn("PYQT6_MISSING_HINT", config)
            self.assertIn("python3-pyqt6", config)
            self.assertIn("Linux Mint", config)
            broken = Path(tmp) / "broken-pyqt"
            (broken / "PyQt6").mkdir(parents=True)
            (broken / "PyQt6" / "__init__.py").write_text(
                'raise ImportError("boom")\n', encoding="utf-8")
            polluted = os.environ | {"PYTHONPATH": str(broken)}
            version = subprocess.run(
                ["/usr/bin/python3", "-E",
                 str(root / "usr/lib/jdlite/launch.py"), "--version"],
                env=polluted, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(version.returncode, 0, version.stderr)
            self.assertEqual(version.stdout.strip(),
                             f"{APP_TITLE} {APP_VERSION}")

        if shutil.which("bsdtar"):
            arch = DIST / f"jdlite-{APP_VERSION}-1-any.pkg.tar.zst"
            listing = subprocess.run(
                ["bsdtar", "-tf", str(arch)],
                check=True, capture_output=True, text=True, timeout=30,
            ).stdout.splitlines()
            self.assertIn("usr/lib/jdlite/requirements.txt", listing)
            self.assertIn("usr/lib/jdlite/LLM.md", listing)
            wrapper = subprocess.run(
                ["bsdtar", "-xOf", str(arch), "usr/bin/jdlite"],
                check=True, capture_output=True, text=True, timeout=30,
            ).stdout
            self.assertIn(
                "exec /usr/bin/python3 -E /usr/lib/jdlite/launch.py", wrapper)
            self.assertEqual(
                subprocess.run(
                    ["bsdtar", "-xOf", str(arch),
                     "usr/lib/jdlite/requirements.txt"],
                    check=True, capture_output=True, text=True, timeout=30,
                ).stdout.encode("utf-8"),
                (ROOT / "requirements.txt").read_bytes(),
            )
        if shutil.which("rpm"):
            rpm = DIST / f"jdlite-{APP_VERSION}-1.noarch.rpm"
            listing = subprocess.run(
                ["rpm", "-qlp", str(rpm)],
                check=True, capture_output=True, text=True, timeout=30,
            ).stdout.splitlines()
            self.assertIn("/usr/lib/jdlite/requirements.txt", listing)
            self.assertIn("/usr/lib/jdlite/LLM.md", listing)


if __name__ == "__main__":
    unittest.main(verbosity=2)
