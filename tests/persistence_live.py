"""Seed, quit, and restart the real JDLite against a disposable profile.

    PYTHONPATH=.:tests python3 tests/persistence_live.py seed
    PYTHONPATH=.:tests python3 tests/persistence_live.py quit
    PYTHONPATH=.:tests python3 tests/persistence_live.py restart

The restart mode stays running so the restored rows can be inspected.  It uses
a separate application/config name, so it never touches a user's JDLite state.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

MODE = sys.argv[1] if len(sys.argv) > 1 else "seed"
ROOT = Path(os.environ.get("JDLITE_PERSIST_ROOT",
                           str(Path(tempfile.gettempdir()) / "jdlite-persist-live")))
DATA_ROOT = ROOT / "config"
os.environ["XDG_CONFIG_HOME"] = str(DATA_ROOT)
os.environ["XDG_CACHE_HOME"] = str(ROOT / "cache")
os.environ["XDG_DATA_HOME"] = str(ROOT / "data")

from PyQt6.QtCore import QTimer  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

import jdlite.app as app_module  # noqa: E402
import jdlite.config as config  # noqa: E402
from jdlite.grabber import GrabLink, GrabPackage  # noqa: E402
from jdlite.store import write_json  # noqa: E402

TEST_APP = "jdlite-persist-live"
config.APP_NAME = TEST_APP
app_module.APP_NAME = TEST_APP
STORE = DATA_ROOT / TEST_APP / "grabber.json"


def make_packages() -> list[GrabPackage]:
    packages: list[GrabPackage] = []
    for index in range(4):
        links = [
            GrabLink(
                url=f"https://example.com/p{index}/file-{number}.bin",
                name=f"file-{index}-{number}.bin",
                size=1024 * (number + 1),
                host="example.com",
                uid=f"persist-{index}-{number}",
            )
            for number in range(21)
        ]
        packages.append(GrabPackage(
            key=f"persist-{index}",
            name=f"Persist package {index + 1}",
            links=links,
        ))
    return packages


def seed() -> None:
    shutil.rmtree(ROOT, ignore_errors=True)
    packages = make_packages()
    write_json(STORE, {
        "version": 1,
        "packages": [package.to_dict() for package in packages],
    }, mode=0o600)
    counts = package_counts(STORE)
    if counts != (4, 84):
        raise SystemExit(f"seed wrote {counts}, expected (4, 84)")
    print(f"SEEDED {len(packages)} packages, "
          f"{sum(len(package.links) for package in packages)} links at {STORE}")


def package_counts(path: Path) -> tuple[int, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, 0
    packages = data.get("packages", [])
    return len(packages), sum(len(package.get("links", []))
                              for package in packages if isinstance(package, dict))


class ProbeWindow(app_module.MainWindow):
    """The real window, with a timer only so a headless run can observe it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        packages, links = len(self.grabber.packages), self.grabber.link_count()
        tray = type(self._tray).__name__ if self._tray is not None else None
        print(f"STARTED packages={packages} links={links} tray={tray}", flush=True)
        if MODE == "quit":
            QTimer.singleShot(900, self._close_to_tray)
            QTimer.singleShot(1200, self._tray_actions)
        else:
            QTimer.singleShot(1200, self._report)

    def _close_to_tray(self) -> None:
        self.close()
        print(f"AFTER_CLOSE visible={self.isVisible()} "
              f"tray_note={self._tray_note_shown}", flush=True)

    def _tray_actions(self) -> None:
        self._tray.act_show.trigger()
        shown = self.isVisible()
        self._tray.act_pause.trigger()
        self._tray.act_start.trigger()
        self._tray.act_clipboard.trigger()
        print(f"TRAY_ACTIONS shown={shown} tray={type(self._tray).__name__}",
              flush=True)
        self._tray.act_quit.trigger()

    def _report(self) -> None:
        packages = self.grabber.packages
        links = self.grabber.link_count()
        print(f"RESTORED packages={len(packages)} links={links}", flush=True)
        if len(packages) != 4 or links != 84:
            raise SystemExit(
                f"restored state is {len(packages)} packages / {links} links, "
                "expected 4 / 84")
        for package in packages:
            print(f"PACKAGE {package.name} links={len(package.links)}", flush=True)
        self.tabs.setCurrentIndex(1)
        QApplication.processEvents()
        image = ROOT / "restored.png"
        self.grab().save(str(image))
        print(f"SCREENSHOT {image}", flush=True)


# app.main imported MainWindow directly; replace that reference for this run.
app_module.MainWindow = ProbeWindow

if MODE == "seed":
    seed()
elif MODE in ("quit", "restart"):
    if not STORE.exists():
        raise SystemExit(f"seed first: {STORE} is missing")
    before = package_counts(STORE)
    if before != (4, 84):
        raise SystemExit(f"seeded store is {before}, expected (4, 84)")
    print(f"BEFORE {before}", flush=True)
    if MODE == "restart":
        print("The restarted application stays running.", flush=True)
    app_module.main([])
else:
    raise SystemExit(f"unknown mode: {MODE}")
