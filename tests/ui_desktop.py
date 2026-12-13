"""Live desktop checks for the real tray, notifications and browser hand-off.

Run the tray checks on a desktop session that has a tray host:

    PYTHONPATH=.:tests python3 tests/ui_desktop.py tray

Run the fallback and browser checks under Xvfb without a session bus, so the
real QDesktopServices code uses the test opener and not the user's browser:

    xvfb-run -a env -u DBUS_SESSION_BUS_ADDRESS QT_QPA_PLATFORM=xcb \
        PYTHONPATH=.:tests python3 tests/ui_desktop.py no-tray
    xvfb-run -a env -u DBUS_SESSION_BUS_ADDRESS QT_QPA_PLATFORM=xcb \
        PYTHONPATH=.:tests python3 tests/ui_desktop.py browser-ok
    xvfb-run -a env -u DBUS_SESSION_BUS_ADDRESS QT_QPA_PLATFORM=xcb \
        PYTHONPATH=.:tests python3 tests/ui_desktop.py browser-fail
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if not __debug__:
    raise SystemExit("run this live check without -O; its checks must not vanish")

MODE = sys.argv[1] if len(sys.argv) > 1 else "tray"
ROOT = Path(tempfile.mkdtemp(prefix=f"jdlite-desktop-{MODE}-"))
os.environ["XDG_CONFIG_HOME"] = str(ROOT / "config")
os.environ["XDG_CACHE_HOME"] = str(ROOT / "cache")
os.environ["XDG_DATA_HOME"] = str(ROOT / "data")

OPEN_LOG = ROOT / "opened.txt"
if MODE == "browser-ok":
    opener_dir = ROOT / "bin"
    opener_dir.mkdir()
    opener = opener_dir / "xdg-open"
    opener.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$JDLITE_OPEN_LOG"\n',
        encoding="utf-8",
    )
    opener.chmod(0o755)
    os.environ["JDLITE_OPEN_LOG"] = str(OPEN_LOG)
    os.environ["PATH"] = f"{opener_dir}:{os.environ.get('PATH', '')}"
    os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
    os.environ.pop("BROWSER", None)
    os.environ["XDG_CURRENT_DESKTOP"] = ""
elif MODE == "browser-fail":
    empty = ROOT / "empty-bin"
    empty.mkdir()
    os.environ["PATH"] = str(empty)
    os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
    os.environ.pop("BROWSER", None)
    os.environ["XDG_CURRENT_DESKTOP"] = ""
elif MODE == "no-tray":
    os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)

from PyQt6.QtCore import qInstallMessageHandler  # noqa: E402
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon  # noqa: E402

from server import LocalServer  # noqa: E402

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.grabber import LinkGrabber  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.scheduler import Scheduler, ScheduleStore  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.mainwindow import MainWindow  # noqa: E402
from jdlite.ui.tray import Tray  # noqa: E402

SLOW = bytes(range(256)) * 8192
MESSAGES: list[str] = []


def _qt_message(_mode, _context, message: str) -> None:
    MESSAGES.append(message)


def pump(app: QApplication, seconds: float) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


def wait_for(app: QApplication, predicate, timeout: float, label: str) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timeout waiting for {label}")


def make_window(app: QApplication, tray_enabled: bool):
    settings = Settings(download_dir=str(ROOT / "downloads"))
    settings.tray_enabled = tray_enabled
    settings.close_to_tray = True
    settings.clipboard_monitor = False
    settings.notify = True
    settings.max_concurrent = 1
    settings.chunks_per_file = 1
    accounts = AccountStore(ROOT / "accounts.json")
    stats = StatsTracker()
    manager = DownloadManager(settings, accounts, stats)
    grabber = LinkGrabber(settings, accounts)
    scheduler = Scheduler(ScheduleStore(ROOT / "schedule.json"))
    window = MainWindow(settings, accounts, stats, manager, grabber,
                        scheduler, apply_theme(app, "dark"))
    window.show()
    pump(app, 0.4)
    return window, manager, grabber, scheduler


def close_window(window: MainWindow, manager: DownloadManager,
                 grabber: LinkGrabber) -> None:
    window._really_quit = True
    window.close()
    manager.shutdown()
    grabber.stop()
    window._ui_timer.stop()
    pump(QApplication.instance(), 0.1)


def run_tray(app: QApplication) -> None:
    assert QSystemTrayIcon.isSystemTrayAvailable(), \
        "run this mode on a desktop with a tray host"
    window, manager, grabber, _scheduler = make_window(app, tray_enabled=True)
    tray = window._tray
    assert isinstance(tray, Tray), f"real tray missing: {tray!r}"
    assert tray.isVisible(), "the tray icon is not visible"
    assert tray.supportsMessages(), "the tray host does not accept notifications"
    menu = tray.contextMenu()
    assert menu is not None, "the real tray has no context menu"
    labels = [action.text() for action in menu.actions()]
    for expected in ("Show window", "Start downloads", "Pause downloads",
                     "Clipboard monitor", "Settings…", "Quit JDLite"):
        assert expected in labels, (expected, labels)
    print("real tray ok:", labels)

    # Clipboard watch changes the real setting and both UI copies of it.
    assert not window.settings.clipboard_monitor
    tray.act_clipboard.trigger()
    pump(app, 0.1)
    assert window.settings.clipboard_monitor
    assert tray.act_clipboard.isChecked()
    assert window.status_clipboard.text() == "Clipboard: on"
    tray.act_clipboard.trigger()
    pump(app, 0.1)
    assert not window.settings.clipboard_monitor
    assert not tray.act_clipboard.isChecked()
    print("tray clipboard toggle ok")

    # Pause and resume a real slow download through the tray actions.
    with LocalServer(SLOW, chunk_delay=0.05) as server:
        package = manager.add_package("Tray live test")
        link = manager.add_link(package, url=server.url("/slow.bin"),
                                name="tray-live.bin", size=len(SLOW),
                                skip_duplicates=False)
        assert link is not None
        tray.act_start.trigger()
        wait_for(app, lambda: link.state == State.ACTIVE, 15, "tray start")
        assert manager.is_running()
        tray.act_pause.trigger()
        wait_for(app, lambda: not manager.is_running()
                 and link.state == State.PAUSED, 10, "tray pause")
        tray.act_start.trigger()
        wait_for(app, lambda: manager.is_running()
                 and link.state in (State.ACTIVE, State.QUEUED), 10,
                 "tray resume")
        manager.stop_all()
        pump(app, 0.2)
    print("tray pause/resume ok")

    window.hide()
    pump(app, 0.1)
    assert not window.isVisible()
    tray.act_show.trigger()
    pump(app, 0.3)
    assert window.isVisible(), "Show window did not restore the window"
    print("tray show/hide ok")

    # Close to tray must hide and keep running; the tray restores it.
    window.close()
    pump(app, 0.4)
    assert not window.isVisible(), "close-to-tray did not hide the window"
    assert window._tray_note_shown, "close-to-tray sent no explanation"
    tray.act_show.trigger()
    pump(app, 0.3)
    assert window.isVisible(), "the hidden window did not come back"
    print("close-to-tray restore ok")

    # Catch the real notification request on the session bus and check that
    # Qt reported no tray warning while delivering it.
    monitor_path = ROOT / "notifications.log"
    monitor = shutil.which("dbus-monitor")
    assert monitor, "dbus-monitor is required for the notification check"
    with open(monitor_path, "w", encoding="utf-8") as output:
        proc = subprocess.Popen(
            [monitor, "--session", "type='method_call'"],
            stdout=output, stderr=subprocess.DEVNULL)
        try:
            pump(app, 0.4)
            MESSAGES.clear()
            tray.notify("JDLite live test", "notification body for the live test")
            pump(app, 1.0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    traffic = monitor_path.read_text(encoding="utf-8", errors="replace")
    assert ("member=Notify" in traffic or "ShowMessage" in traffic), \
        "the notification did not reach the session bus"
    assert "JDLite live test" in traffic
    assert "notification body for the live test" in traffic
    noise = [line for line in MESSAGES
             if "QSystemTrayIcon" in line or "No Icon" in line]
    assert not noise, f"notification produced Qt warnings: {noise}"
    print("real notification ok: session-bus Notify observed")

    tray.act_quit.trigger()
    pump(app, 0.5)
    assert window._really_quit, "Quit JDLite did not set the quit flag"
    assert not window.isVisible(), "Quit JDLite left the window visible"
    assert window._tray is None, "Quit JDLite left the tray icon alive"
    print("tray quit ok")


def run_no_tray(app: QApplication) -> None:
    assert not QSystemTrayIcon.isSystemTrayAvailable(), \
        "this mode must run without a tray host"
    window, manager, grabber, _scheduler = make_window(app, tray_enabled=True)
    assert window._tray is None, "a tray icon appeared without a tray host"
    assert window.isVisible(), "the app did not stay usable without a tray"
    MESSAGES.clear()
    window._notify("JDLite no-tray test", "must not call a missing tray")
    window._periodic()
    pump(app, 0.2)
    noise = [line for line in MESSAGES
             if "QSystemTrayIcon" in line or "No Icon" in line]
    assert not noise, f"no-tray notification produced warnings: {noise}"
    window.close()
    pump(app, 0.3)
    assert not window.isVisible(), "close did not finish without a tray"
    assert window._tray is None
    print("no-tray fallback ok: app stayed usable and closed normally")


def run_browser(app: QApplication, should_open: bool) -> None:
    window, manager, grabber, _scheduler = make_window(app, tray_enabled=False)
    url = "https://example.com/captcha?token=live-test"
    MESSAGES.clear()
    opened = window._open_in_browser(url)
    if should_open:
        assert opened, "the real desktop opener rejected a valid URL"
        wait_for(app, lambda: OPEN_LOG.exists(), 5, "the xdg-open call")
        calls = OPEN_LOG.read_text(encoding="utf-8").splitlines()
        assert calls == [url], calls
        assert "Could not open" not in window.statusBar().currentMessage()
        print("browser hand-off ok: xdg-open received", calls)
    else:
        assert not opened, "the missing desktop opener was reported as success"
        message = window.statusBar().currentMessage()
        assert "Could not open the captcha" in message, message
        assert url in message, message
        assert any("Unable to detect" in line or "qt.qpa.services" in line
                   for line in MESSAGES), MESSAGES
        print("browser failure surfaced:", message)
    close_window(window, manager, grabber)


def main() -> int:
    qInstallMessageHandler(_qt_message)
    app = QApplication([])
    app.setApplicationName("JDLite desktop test")
    if MODE == "tray":
        run_tray(app)
    elif MODE == "no-tray":
        run_no_tray(app)
    elif MODE == "browser-ok":
        run_browser(app, True)
    elif MODE == "browser-fail":
        run_browser(app, False)
    else:
        raise SystemExit(f"unknown mode: {MODE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
