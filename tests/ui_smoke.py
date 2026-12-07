"""End-to-end GUI smoke test: real window, real downloads, real screenshots.

Run with:  QT_QPA_PLATFORM=offscreen PYTHONPATH=. python3 tests/ui_smoke.py [outdir]
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

TMP = Path(tempfile.mkdtemp(prefix="jdlite-ui-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from server import LocalServer  # noqa: E402

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.grabber import LinkGrabber  # noqa: E402
from jdlite.manager import DOWNLOADS_FILE, DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.scheduler import Scheduler, ScheduleStore  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.extractor import Candidate  # noqa: E402
from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.accounts_dialog import AccountsDialog  # noqa: E402
from jdlite.ui.mainwindow import MainWindow  # noqa: E402
from jdlite.ui.scheduler_dialog import SchedulerDialog  # noqa: E402
from jdlite.ui.settings_dialog import SettingsDialog  # noqa: E402
from jdlite.ui.stats_dialog import StatsDialog  # noqa: E402

PAYLOAD = bytes(range(256)) * 2048
PAYLOAD += b"ui-smoke"
PAGE = b"""<html><head><title>Demo Page</title></head><body>
<a href="/file.bin">file</a>
<a href="/second.bin">second</a>
<a href="/movie.mp4">movie</a>
</body></html>"""
EMPTY_PAGE = b"<html><head><title>Empty Page</title></head><body></body></html>"
EXTRACTOR_NEWS = b"""<html><head><title>Extractor News</title></head><body>
<a href="/extractor-article">story</a>
</body></html>"""
EXTRACTOR_ARTICLE = b"""<html><head><title>Extractor Article</title></head><body>
<a href="/clip.mp4">video</a>
</body></html>"""
EXTRACTOR_EMPTY_NEWS = b"""<html><head><title>Extractor Empty</title></head><body>
<a href="/extractor-empty-article">story</a>
</body></html>"""
EXTRACTOR_EMPTY_ARTICLE = b"""<html><head><title>No video here</title></head><body>
<p>Article text only.</p>
</body></html>"""


class FakeTray:
    """Stands in for a real tray so the desktop-only code paths run headless."""

    def __init__(self) -> None:
        self.notes: list[tuple[str, str]] = []

    def update_status(self, *args) -> None:
        pass

    def set_clipboard(self, value: bool) -> None:
        pass

    def notify(self, title: str, message: str) -> None:
        self.notes.append((title, message))

    def show(self) -> None:
        pass

    def hide(self) -> None:
        pass

    def deleteLater(self) -> None:
        pass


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
    raise SystemExit(f"timeout waiting for {label}")


def main() -> int:
    outdir = Path(sys.argv[1]) if len(sys.argv) > 1 else TMP
    outdir.mkdir(parents=True, exist_ok=True)

    app = QApplication([])
    app.setApplicationName("JDLite")
    settings = Settings(download_dir=str(TMP / "downloads"))
    settings.theme = "dark"
    settings.max_concurrent = 2
    settings.chunks_per_file = 2
    settings.clipboard_monitor = False
    settings.tray_enabled = False
    colors = apply_theme(app, "dark")

    accounts = AccountStore(TMP / "accounts.json")
    stats = StatsTracker()
    manager = DownloadManager(settings, accounts, stats)
    grabber = LinkGrabber(settings, accounts)
    scheduler = Scheduler(ScheduleStore(TMP / "schedule.json"))
    window = MainWindow(settings, accounts, stats, manager, grabber, scheduler, colors)
    window.resize(1280, 800)
    window.show()
    pump(app, 0.4)

    web = LocalServer(PAYLOAD, page=PAGE, pages={
        "/empty": EMPTY_PAGE,
        "/extractor-news": EXTRACTOR_NEWS,
        "/extractor-article": EXTRACTOR_ARTICLE,
        "/extractor-empty-news": EXTRACTOR_EMPTY_NEWS,
        "/extractor-empty-article": EXTRACTOR_EMPTY_ARTICLE,
    })
    with web:
        window._analyze([web.url("/page"), web.url("/file.bin")])
        wait_for(app, lambda: not grabber.busy, 25, "link analysis")
        pump(app, 0.4)
        assert grabber.link_count() >= 3, f"only {grabber.link_count()} links grabbed"
        window.tabs.setCurrentIndex(1)
        pump(app, 0.3)
        window.grab().save(str(outdir / "jdlite-linkgrabber.png"))

        window.grabber_page.tree.selectAll()
        window._move_grabbed()
        pump(app, 0.5)
        wait_for(app, lambda: manager.pending_count() == 0, 40, "downloads to finish")
        pump(app, 0.5)

        finished = [link for _pkg, link in manager.iter_links() if link.state == State.FINISHED]
        assert finished, "no finished links"
        for link in finished:
            path = Path(link.path)
            assert path.exists(), f"missing file {path}"
            if path.name.startswith(("second", "file")) and path.stat().st_size == len(PAYLOAD):
                assert hashlib.sha256(path.read_bytes()).hexdigest() == \
                    hashlib.sha256(PAYLOAD).hexdigest(), "payload mismatch"
        window.tree.selectAll()
        pump(app, 0.4)
        window.grab().save(str(outdir / "jdlite-downloads.png"))
        print("finished links:", [(link.name, link.size, link.state) for link in finished])
        print("download dir:", sorted(p.name for p in Path(settings.download_dir).iterdir()))

        # A real analyzer-to-grabber pass over a page with no links: the empty
        # package must disappear and the user must still get a reason.
        statuses: list[str] = []
        grabber.status.connect(statuses.append)
        window._analyze([web.url("/empty")])
        wait_for(app, lambda: not grabber.busy, 20, "empty page analysis")
        pump(app, 0.3)
        assert not any(package.name == "Empty Page" for package in grabber.packages), \
            "an empty analysis package stayed in the LinkGrabber"
        assert any("No downloadable links" in message for message in statuses), \
            f"no explanation for the empty page: {statuses}"
        print("live empty-page cleanup ok")

        # A no-media extractor article must produce no yt-dlp entry, while its
        # real media link is still crawled, through the real grabber.
        calls = TMP / "extractor-calls"
        fake_ytdlp = TMP / "fake-yt-dlp"
        fake_ytdlp.write_text(f'''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(calls)!r}).open("a", encoding="utf-8") as handle:
    handle.write(args[-1] + chr(10))
print(json.dumps({{"title": "Article", "ext": "unknown_video",
                   "url": args[-1], "direct": True, "_type": "video"}}))
''', encoding="utf-8")
        fake_ytdlp.chmod(0o755)
        settings.ytdlp_path = str(fake_ytdlp)
        article = web.url("/extractor-article")
        empty_article = web.url("/extractor-empty-article")

        def match(url: str) -> str | None:
            return "NewsIE" if url in (article, empty_article) else None

        with patch("jdlite.extractor.extractor_for", side_effect=match):
            window._analyze([web.url("/extractor-news")])
            wait_for(app, lambda: not grabber.busy, 20, "extractor article analysis")
            pump(app, 0.3)
            package = next((p for p in grabber.packages
                            if p.name == "Extractor News"), None)
            assert package is not None and package.links, "the article's media was lost"
            assert [link.name for link in package.links] == ["clip.mp4"], \
                [(link.name, link.engine) for link in package.links]
            assert all(link.engine == "http" for link in package.links), \
                "a no-media extractor article became a yt-dlp job"
            assert calls.read_text().splitlines() == [article]

            window._analyze([web.url("/extractor-empty-news")])
            wait_for(app, lambda: not grabber.busy, 20, "empty extractor analysis")
            pump(app, 0.3)
            assert not any(p.name == "Extractor Empty" for p in grabber.packages), \
                "a no-media extractor article left an empty package"
            assert any("No downloadable links in Extractor Empty" in message
                       for message in statuses), statuses
            assert sorted(calls.read_text().splitlines()) == \
                sorted([article, empty_article])
        print("extractor no-media grabber flow ok")

    # A slow transfer, so the progress bar, speed and ETA can be inspected.
    big = bytes(range(256)) * 16384  # 4 MiB
    slow = LocalServer(big, chunk_delay=0.04)
    with slow:
        window._analyze([slow.url("/slow.bin")])
        wait_for(app, lambda: not grabber.busy, 25, "slow link analysis")
        window._move_grabbed()
        window.tabs.setCurrentIndex(0)
        pump(app, 1.6)
        window.grab().save(str(outdir / "jdlite-active.png"))
        wait_for(app, lambda: manager.pending_count() == 0, 40, "slow download to finish")
        pump(app, 1.2)
        window.grab().save(str(outdir / "jdlite-finished.png"))
        window.tree.clearSelection()
        package_item = window.tree.topLevelItem(window.tree.topLevelItemCount() - 1)
        if package_item is not None and package_item.childCount():
            package_item.child(0).setSelected(True)
            pump(app, 0.4)
            window.grab().save(str(outdir / "jdlite-details.png"))

    # Captcha hand-off through the real window: the challenged row pauses, the
    # dock opens one browser tab, a pasted session resumes and the file lands.
    captcha_payload = b"captcha-smoke-payload" * 4096
    with (LocalServer(captcha_payload, challenge_path="/captcha.bin",
                      challenge_cookie="session=passed") as challenge_server,
          patch("jdlite.ui.mainwindow.QDesktopServices.openUrl",
                return_value=True) as opened):
        package = manager.add_package("Captcha Smoke")
        challenged = manager.add_link(
            package, url=challenge_server.url("/captcha.bin"),
            name="captcha-smoke.bin", size=len(captcha_payload))
        assert challenged is not None
        manager.start_all()
        wait_for(app, lambda: challenged.state == State.CHALLENGE, 20,
                 "captcha challenge")
        pump(app, 0.4)
        assert window.captcha_dock.isVisible(), "the captcha dock did not open"
        assert window.captcha_panel.list.count() == 1, \
            window.captcha_panel.list.count()
        assert "captcha-smoke.bin" in window.captcha_panel.list.item(0).text()
        assert opened.call_count == 1, "the challenge was opened exactly once"
        assert not Path(challenged.path).exists(), "the 403 page was saved as a file"
        window.grab().save(str(outdir / "jdlite-captcha.png"))
        window.captcha_panel.session.setPlainText("session=passed")
        window.captcha_panel.resume_button.click()
        wait_for(app, lambda: challenged.state == State.FINISHED, 25,
                 "captcha session resume")
        pump(app, 0.4)
        assert Path(challenged.path).read_bytes() == captcha_payload, \
            "the session did not unlock the protected file"
        assert not window.captcha_dock.isVisible(), \
            "the empty captcha dock stayed open"
        print("captcha hand-off ok:", challenged.name, challenged.state)

    # Every dialog must build and read its widgets without touching the network.
    dialogs = [
        SettingsDialog(settings, colors, window),
        AccountsDialog(accounts, window),
        SchedulerDialog(scheduler, window),
        StatsDialog(stats, colors, window),
    ]
    for dialog in dialogs:
        dialog.resize(760, 600)
        dialog.show()
        pump(app, 0.15)
        dialog.grab().save(str(outdir / f"dialog-{type(dialog).__name__}.png"))
        if isinstance(dialog, (SettingsDialog, SchedulerDialog)):
            dialog.accept()          # exercises reading every field back
        dialog.close()
        app.processEvents()
    print("dialogs built:", [type(dialog).__name__ for dialog in dialogs])

    # Sweep the desktop-only handlers (tray updates, selection, scheduler).
    fake_tray = FakeTray()
    window._tray = fake_tray
    window._on_stats({"speed": 1024.0, "active": 1, "pending": 2, "waiting": 1,
                      "remaining": 4096, "connections": 2, "running": True})
    window._on_stats({"speed": 0.0, "active": 0, "pending": 0, "waiting": 0,
                      "remaining": 0, "connections": 0, "running": True})
    window._on_selection({})
    window._on_selection({"count": 1, "name": "slow.bin", "host": "127.0.0.1",
                          "size": 4096, "completed": 4096, "state": "Finished",
                          "path": str(TMP / "downloads" / "slow.bin"), "speed": 0,
                          "eta": None, "error": ""})
    window._notify("Test", "notification")
    window._on_scheduled("speedlimit_on")
    window._on_scheduled("speedlimit_off")
    window._on_scheduled("clipboard_off")
    window._on_scheduled("clipboard_on")
    window._periodic()
    window._apply_settings_to_ui()
    window._apply_log_visibility()
    pump(app, 0.2)
    assert fake_tray.notes, "notification should reach the tray"
    print("handler sweep ok; tray notes:", len(fake_tray.notes))
    window._tray = None

    # LinkGrabber: results survive a superseded run and a package move.
    grabber = LinkGrabber(settings, accounts)
    grabber._run = 5
    grabber._busy = True
    grabber._events.put(("link", {
        "run": 4, "key": "k1",
        "candidate": Candidate.make("https://example.com/old.bin")}))
    grabber._events.put(("done", {"run": 4, "text": ""}))
    grabber._drain()
    assert grabber.busy, "a superseded run must not clear the busy flag"
    assert grabber.packages and grabber.packages[0].links[0].url.endswith("old.bin")
    grabber.remove_links({grabber.packages[0].links[0].uid})
    assert grabber.packages == []
    grabber._events.put(("link", {
        "run": 4, "key": "k1",
        "candidate": Candidate.make("https://example.com/new.bin")}))
    grabber._drain()
    assert len(grabber.packages) == 1 and len(grabber.packages[0].links) == 1, \
        "a later link for a moved package must be visible again"
    grabber._run = 6
    grabber._busy = True
    grabber._events.put(("package", {"run": 6, "key": "empty",
                                     "name": "Empty page"}))
    grabber._events.put(("done", {"run": 6, "text": ""}))
    grabber._drain()
    assert not any(package.key == "empty" for package in grabber.packages), \
        "a package with no links must not stay as a dead-end row"
    assert len(grabber.packages) == 1
    grabber._run = 7
    grabber._busy = True
    grabber._events.put(("package", {"run": 6, "key": "old-empty",
                                     "name": "Old Empty"}))
    grabber._events.put(("done", {"run": 6, "text": ""}))
    grabber._drain()
    assert not any(package.key == "old-empty" for package in grabber.packages), \
        "a superseded run leaked its empty package"
    assert grabber.busy, "a superseded done must not clear the busy flag"
    grabber.stop()
    print("linkgrabber retention ok; empty packages dropped")

    # Theme switching must survive auto -> dark -> light -> auto.
    for theme in ("light", "auto", "dark"):
        window.settings.theme = theme
        window._apply_theme()
        pump(app, 0.15)
    window.grab().save(str(outdir / "jdlite-retrofit.png"))

    # Auto-move must move only the links the finished analysis produced.
    live = window.grabber
    live._run += 1
    run = live._run
    live._events.put(("link", {"key": "staged",
                                "candidate": Candidate.make("https://example.com/staged.bin")}))
    live._drain()
    live._events.put(("link", {"run": run, "key": "auto",
                                "candidate": Candidate.make("https://example.com/auto.bin")}))
    live._events.put(("done", {"run": run, "text": ""}))
    live._drain()
    settings.clipboard_auto_start = True
    auto_start_before = settings.auto_start
    settings.auto_start = False
    window._on_grab_finished(1)
    settings.auto_start = auto_start_before
    moved = [link.name for _pkg, link in window.manager.iter_links()
             if link.name.endswith("auto.bin")]
    assert moved, "the analysed link should be moved to Downloads"
    assert any(link.url.endswith("staged.bin")
               for package in live.packages for link in package.links), \
        "unrelated staged links must stay in the grabber"
    print("auto-move scope ok")

    # Hiding the window (tray) must not record the log dock as hidden.
    window.hide()
    window._save_ui()
    from jdlite.config import config_dir

    ui_data = json.loads((config_dir() / "ui.json").read_text())
    assert ui_data["log_visible"] is True, "hiding the window forgot the log dock"
    window.show()
    pump(app, 0.2)
    print("hidden-window UI state ok")

    window._really_quit = True
    window.close()
    print("screenshots:", ", ".join(sorted(p.name for p in outdir.glob("*.png"))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
