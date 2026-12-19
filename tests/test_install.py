"""The local installer installs a self-contained, versioned application."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from jdlite.config import APP_ID, APP_NAME, APP_TITLE, APP_VERSION

ROOT = Path(__file__).resolve().parents[1]


def desktop_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            fields[key] = value
    return fields


class LocalInstallTest(unittest.TestCase):
    def _run(self, args: list[str], *, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
        result = subprocess.run(
            args, cwd=cwd, env=env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(
            result.returncode, 0,
            f"{' '.join(args)} failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return result

    def test_run_and_install_work_when_venv_python_lacks_pyqt6(self):
        system_python = Path("/usr/bin/python3")
        if not system_python.is_file():
            self.skipTest("no /usr/bin/python3")
        probe = subprocess.run(
            [str(system_python), "-c", "import PyQt6.QtWidgets"],
            capture_output=True, text=True, timeout=30,
        )
        if probe.returncode != 0:
            self.skipTest("system python has no PyQt6")

        with tempfile.TemporaryDirectory(prefix="jdlite-venv-") as tmp:
            root = Path(tmp)
            home = root / "home"
            data = root / "data"
            config = root / "config"
            cache = root / "cache"
            fake_bin = root / "venv-bin"
            for path in (home, data, config, cache, fake_bin):
                path.mkdir()
            fake_python = fake_bin / "python3"
            fake_python.write_text(
                "#!/bin/sh\nexec /usr/bin/python3 -S \"$@\"\n", encoding="utf-8")
            fake_python.chmod(0o755)

            env = os.environ.copy()
            env.update({
                "HOME": str(home),
                "XDG_DATA_HOME": str(data),
                "XDG_CONFIG_HOME": str(config),
                "XDG_CACHE_HOME": str(cache),
                "PATH": str(fake_bin) + os.pathsep + env.get("PATH", ""),
                "LANG": "C.UTF-8",
            })
            env.pop("PYTHONPATH", None)
            env.pop("PYTHONHOME", None)

            missing = subprocess.run(
                [str(fake_python), "-c", "import PyQt6"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(missing.returncode, 0,
                                "fake venv python unexpectedly has PyQt6")

            # run.sh must fall back to /usr/bin/python3, not the venv python.
            run = self._run([str(ROOT / "run.sh"), "--version"],
                            env=env, cwd=ROOT)
            self.assertEqual(run.stdout.strip(), f"{APP_TITLE} {APP_VERSION}")

            # The installed launcher must record and use that interpreter too.
            installed = self._run([str(ROOT / "install.sh")], env=env, cwd=root)
            self.assertIn(f"Installed {APP_TITLE} {APP_VERSION}", installed.stdout)
            launcher = home / ".local" / "bin" / "jdlite"
            launcher_text = launcher.read_text(encoding="utf-8")
            self.assertIn(str(system_python), launcher_text)
            self.assertIn(" -E ", launcher_text)
            installed_version = self._run(
                [str(launcher), "--version"], env=env, cwd=root).stdout.strip()
            self.assertEqual(installed_version, f"{APP_TITLE} {APP_VERSION}")

            # The installed launcher ignores PYTHONPATH, even when it contains
            # a broken PyQt6 module, while the active venv also lacks PyQt6.
            bare_broken = root / "bare-broken-pyqt"
            (bare_broken / "PyQt6").mkdir(parents=True)
            (bare_broken / "PyQt6" / "__init__.py").write_text(
                'raise ImportError("boom")\n', encoding="utf-8")
            polluted_env = env | {"PYTHONPATH": str(bare_broken)}
            polluted_version = self._run(
                [str(launcher), "--version"], env=polluted_env,
                cwd=root).stdout.strip()
            self.assertEqual(polluted_version, f"{APP_TITLE} {APP_VERSION}")

            # A direct `python -m jdlite` without PyQt6 explains the dependency.
            direct_env = env | {"PYTHONPATH": str(ROOT)}
            direct = subprocess.run(
                [str(fake_python), "-m", "jdlite", "--version"],
                cwd=ROOT, env=direct_env, capture_output=True, text=True,
                timeout=30,
            )
            self.assertEqual(direct.returncode, 1)
            self.assertIn("PyQt6", direct.stderr)
            self.assertIn("python3-pyqt6", direct.stderr)
            self.assertIn("Linux Mint", direct.stderr)
            launch = subprocess.run(
                [str(fake_python), str(ROOT / "packaging" / "launch.py"),
                 "--version"],
                cwd=ROOT, env=direct_env, capture_output=True, text=True,
                timeout=30,
            )
            self.assertEqual(launch.returncode, 1)
            self.assertIn("PyQt6", launch.stderr)
            self.assertIn("Linux Mint", launch.stderr)

            # A broken PyQt6 shared library also gets the hint, not a traceback.
            broken = root / "broken-pyqt"
            (broken / "PyQt6").mkdir(parents=True)
            (broken / "PyQt6" / "__init__.py").write_text(
                'raise ImportError("libQt6Widgets.so.6: cannot open shared '
                'object file")\n', encoding="utf-8")
            broken_env = direct_env | {
                "PYTHONPATH": os.pathsep.join((str(broken), str(ROOT)))}
            for broken_env_case in (
                broken_env,
                direct_env | {"PYTHONPATH": os.pathsep.join(
                    (str(bare_broken), str(ROOT)))},
            ):
                for argv in (
                    [str(fake_python), "-m", "jdlite", "--version"],
                    [str(fake_python), str(ROOT / "packaging" / "launch.py"),
                     "--version"],
                ):
                    with self.subTest(argv=argv, env=broken_env_case):
                        broken_run = subprocess.run(
                            argv, cwd=ROOT, env=broken_env_case,
                            capture_output=True, text=True, timeout=30,
                        )
                        self.assertEqual(broken_run.returncode, 1)
                        self.assertIn("PyQt6", broken_run.stderr)
                        self.assertNotIn("Traceback", broken_run.stderr)

    def test_install_is_versioned_self_contained_and_uninstalls(self):
        self.assertRegex(APP_VERSION, r"^\d+\.\d+\.\d+$")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"Current release: **{APP_VERSION}**", readme)
        with tempfile.TemporaryDirectory(prefix="jdlite-install-") as tmp:
            root = Path(tmp)
            home = root / "home"
            data = root / "data"
            config = root / "config"
            cache = root / "cache"
            for path in (home, data, config, cache):
                path.mkdir()

            env = os.environ.copy()
            env.update({
                "HOME": str(home),
                "XDG_DATA_HOME": str(data),
                "XDG_CONFIG_HOME": str(config),
                "XDG_CACHE_HOME": str(cache),
                "LANG": "C.UTF-8",
            })
            env.pop("PYTHONPATH", None)
            env.pop("PYTHONHOME", None)

            # Neither the installer nor the launcher may import a package
            # from the caller's directory.
            shadow = root / "shadow"
            (shadow / "jdlite").mkdir(parents=True)
            (shadow / "jdlite" / "__init__.py").write_text(
                'raise SystemExit("shadow jdlite package was imported")\n')
            shadow_env = env | {"PYTHONPATH": str(shadow)}

            source = ROOT / "install.sh"
            help_text = self._run(
                [str(source), "--help"], env=shadow_env, cwd=shadow).stdout
            self.assertIn("--version", help_text)
            self.assertIn("--uninstall", help_text)
            self.assertNotIn("set -euo", help_text)
            reported = self._run(
                [str(source), "--version"], env=shadow_env, cwd=shadow).stdout.strip()
            self.assertEqual(reported, f"{APP_TITLE} {APP_VERSION}")

            installed = self._run([str(source)], env=shadow_env, cwd=shadow)
            self.assertIn(f"Installed {APP_TITLE} {APP_VERSION}", installed.stdout)

            app_dir = data / APP_NAME
            launcher = home / ".local" / "bin" / APP_NAME
            desktop = data / "applications" / f"{APP_ID}.desktop"
            icon = data / "icons" / "hicolor" / "scalable" / "apps" / f"{APP_ID}.svg"
            self.assertEqual((app_dir / "VERSION").read_text().strip(), APP_VERSION)
            self.assertTrue((app_dir / "jdlite" / "app.py").is_file())
            self.assertEqual(
                (app_dir / "LLM.md").read_bytes(),
                (ROOT / "docs" / "LLM.md").read_bytes(),
            )
            self.assertEqual(
                (app_dir / "requirements.txt").read_bytes(),
                (ROOT / "requirements.txt").read_bytes(),
            )
            self.assertIn("LLM guide", installed.stdout)
            self.assertTrue(os.access(launcher, os.X_OK))
            self.assertTrue(desktop.is_file())
            self.assertIn("<svg", icon.read_text(encoding="utf-8")[:500])
            self.assertFalse((data / "applications" / "jdlite.desktop").exists())
            self.assertFalse((icon.parent / "jdlite.svg").exists())

            launch_py = app_dir / "launch.py"
            self.assertEqual(
                launch_py.read_bytes(),
                (ROOT / "packaging" / "launch.py").read_bytes(),
            )
            self.assertTrue(os.access(launch_py, os.X_OK))
            launcher_text = launcher.read_text()
            self.assertIn(str(launch_py), launcher_text)
            self.assertIn(" -E ", launcher_text)
            self.assertNotIn("-m jdlite", launcher_text)
            self.assertNotIn(str(ROOT), launcher_text,
                             "the launcher must run the installed copy, not the checkout")
            installed_entry = desktop_fields(desktop.read_text())
            packaged = ROOT / "packaging" / f"{APP_ID}.desktop"
            packaged_entry = desktop_fields(packaged.read_text())
            self.assertEqual(installed_entry["Exec"], f'"{launcher}" %U')
            self.assertEqual(installed_entry["Icon"], str(icon))
            self.assertEqual(packaged_entry["Exec"], f"{APP_NAME} %U")
            self.assertEqual(packaged_entry["Icon"], APP_ID)
            for key in ("Type", "Version", "Name", "GenericName", "Comment",
                        "Terminal", "Categories", "Keywords", "StartupNotify",
                        "StartupWMClass", "X-JDLite-Version"):
                self.assertEqual(installed_entry.get(key), packaged_entry.get(key), key)
            self.assertEqual(installed_entry["Name"], APP_TITLE)
            self.assertEqual(installed_entry["StartupWMClass"], APP_NAME)
            self.assertEqual(installed_entry["X-JDLite-Version"], APP_VERSION)

            validator = shutil.which("desktop-file-validate")
            if validator:
                self._run([validator, str(desktop)], env=env, cwd=root)
                self._run([validator, str(packaged)], env=env, cwd=ROOT)

            installed_version = self._run(
                [str(launcher), "--version"], env=env, cwd=root).stdout.strip()
            self.assertEqual(installed_version, f"{APP_TITLE} {APP_VERSION}")
            shadow_version = self._run(
                [str(launcher), "--version"], env=shadow_env, cwd=shadow,
            ).stdout.strip()
            self.assertEqual(shadow_version, f"{APP_TITLE} {APP_VERSION}")

            self._run([str(source), "--uninstall"], env=shadow_env, cwd=shadow)
            self.assertFalse(app_dir.exists())
            self.assertFalse(launcher.exists())
            self.assertFalse(desktop.exists())
            self.assertFalse(icon.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
