"""Application bootstrap: logging, single instance, theme and environment check."""
from __future__ import annotations

import argparse
import logging
import os
import platform
import shlex
import shutil
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

from .accounts import AccountStore
from .agent_log import default_agent_log
from .archive import library_available, library_report, missing_tool_packages, tools_report
from .config import (
    APP_ID,
    APP_NAME,
    APP_TAGLINE,
    APP_TITLE,
    APP_VERSION,
    GRABBER_FILE,
    config_dir,
    data_dir,
    log_dir,
    Settings,
    load_settings,
)
from .engine_ytdlp import find_ytdlp
from .grabber import LinkGrabber
from .icons import app_icon
from .manager import DownloadManager
from .scheduler import Scheduler, ScheduleStore
from .stats import StatsTracker
from .theme import apply_theme
from .ui.mainwindow import MainWindow

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ logging
def setup_logging(level: str = "info") -> None:
    numeric = getattr(logging, (level or "info").upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(numeric)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    try:
        log_dir().mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir() / "jdlite.log", maxBytes=2 * 1024 * 1024, backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError:
        pass
    if sys.stderr is not None and sys.stderr.isatty():
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)


# ------------------------------------------------------------------ environment check
def install_hint(packages: list[str]) -> str:
    """Pacman command naming only the helpers that are actually missing."""
    return f"sudo pacman -S {' '.join(packages)}" if packages else ""


def _tool_version(executable: str, args: list[str]) -> str:
    if not executable:
        return ""
    try:
        import subprocess

        completed = subprocess.run([executable, *args], capture_output=True, text=True,
                                   timeout=10)
        first = (completed.stdout or completed.stderr or "").strip().splitlines()
        return first[0].strip() if first else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def environment_rows(
    settings: Settings | None = None,
) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """Return (rows, missing descriptions, missing package names)."""
    from PyQt6.QtCore import PYQT_VERSION_STR, QT_VERSION_STR

    settings = settings or load_settings()
    rows: list[tuple[str, str]] = [
        ("Qt", f"{QT_VERSION_STR} (PyQt6 {PYQT_VERSION_STR})"),
        ("Python", platform.python_version()),
        ("Desktop", f"{os.environ.get('XDG_CURRENT_DESKTOP', 'unknown')} "
                     f"({os.environ.get('XDG_SESSION_TYPE', '?')})"),
        ("Download folder", settings.download_dir),
        ("Config folder", str(config_dir())),
    ]
    ytdlp = find_ytdlp(settings.ytdlp_path)
    rows.append(("yt-dlp", f"{ytdlp}  {_tool_version(ytdlp, ['--version'])}".strip()
                 if ytdlp else "NOT INSTALLED"))
    from .ytdlp_registry import extractor_inventory

    inventory = extractor_inventory(ytdlp)
    if inventory.site:
        detail = inventory.label
        if inventory.source != "python":
            # --list-extractors is an inventory, not URL matching; say so
            # instead of implying the checkbox is doing something.
            detail += " — listing only; URL matching needs the yt-dlp Python package"
        rows.append(("yt-dlp extractors", detail))
    else:
        rows.append(("yt-dlp extractors", "unavailable — "
                     + (inventory.detail or "yt-dlp is not installed")))
    for tool, path in tools_report().items():
        rows.append((tool, path or "NOT INSTALLED"))
    rows.append(("libarchive", library_report()))
    for tool in ("ffmpeg", "notify-send", "secret-tool"):
        path = shutil.which(tool) or ""
        version = _tool_version(path, ["-version"]) if tool == "ffmpeg" else ""
        rows.append((tool, f"{path}  {version}".strip() if path else "NOT INSTALLED"))
    rows.append(("Tray support", "available" if QSystemTrayIcon.isSystemTrayAvailable()
                 else "no system tray in this session"))

    missing: list[str] = []
    packages: list[str] = []
    if not ytdlp:
        missing.append("yt-dlp — media sites (YouTube, Vimeo, SoundCloud, …)")
        packages.append("yt-dlp")
    names = missing_tool_packages()
    library = library_available()
    if "unzip" in names:
        missing.append("unzip — ZIP extraction")
        packages.append("unzip")
    if "unrar" in names:
        missing.append("unrar — "
                       + ("solid and multi-volume RAR (regular RAR3/RAR5 use libarchive)"
                          if library else "RAR extraction"))
        packages.append("unrar")
    if "7zip" in names:
        missing.append("7zip — "
                       + ("split .001 volumes (single 7z files use libarchive)"
                          if library else "7z/zipx extraction"))
        packages.append("7zip")
    if not shutil.which("ffmpeg"):
        missing.append("ffmpeg — merging separate video/audio streams")
        packages.append("ffmpeg")
    return rows, missing, packages


def _session_has_display() -> bool:
    """Best-effort check that the graphical session's socket is reachable."""
    wayland = os.environ.get("WAYLAND_DISPLAY", "")
    if wayland:
        if os.path.isabs(wayland) and Path(wayland).exists():
            return True
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if runtime and (Path(runtime) / wayland).exists():
            return True
    display = os.environ.get("DISPLAY", "")
    if display.startswith(":"):
        number = display[1:].split(".")[0]
        return (Path("/tmp/.X11-unix") / f"X{number}").exists()
    return bool(display and ":" in display)


def environment_report(settings: Settings | None = None) -> str:
    rows, missing, packages = environment_rows(settings)
    lines = [f"<h3>{APP_TITLE} {APP_VERSION} — system check</h3>",
             "<table cellspacing='4'>"]
    for label, value in rows:
        lines.append(f"<tr><td><b>{label}</b></td><td>{value}</td></tr>")
    lines.append("</table>")
    if missing:
        lines.append("<p><b>Optional packages missing:</b></p><ul>")
        for item in missing:
            lines.append(f"<li>{item}</li>")
        lines.append("</ul>")
        hint = install_hint(packages)
        if hint:
            lines.append(f"<p>Install with: <code>{hint}</code></p>")
    else:
        lines.append("<p>All optional helpers are installed.</p>")
    if library_available():
        lines.append("<p>libarchive extracts RAR3, RAR5 and 7z in-process; "
                     "unrar/7zip are only needed for solid RAR and split volumes.</p>")
    lines.append("<p><b>Required to run:</b> PyQt6 — installed. Archive extraction uses "
                 "libarchive or the fallback tools above.</p>")
    return "".join(lines)


def environment_text(settings: Settings | None = None) -> str:
    rows, missing, packages = environment_rows(settings)
    width = max(len(label) for label, _ in rows) + 2
    out = [f"{APP_TITLE} {APP_VERSION} — system check", ""]
    for label, value in rows:
        out.append(f"  {label.ljust(width)} {value}")
    out.append("")
    if missing:
        out.append("Optional packages missing:")
        for item in missing:
            out.append(f"  - {item}")
        out.append("")
        hint = install_hint(packages)
        if hint:
            out.append(f"Install them with: {hint}")
    else:
        out.append("All optional helpers are installed.")
    if library_available():
        out.append("libarchive extracts RAR3, RAR5 and 7z in-process; unrar/7zip are "
                   "only needed for solid RAR and split volumes.")
    out.append("")
    out.append("Required to run: PyQt6 — installed. Archive extraction uses libarchive "
               "or the fallback tools above.")
    return "\n".join(out)


# ------------------------------------------------------------------ single instance
class InstanceServer:
    def __init__(self, on_urls, name: str | None = None) -> None:
        # Tests pass their own name, so they cannot remove the socket of a
        # running application with the real per-user name.
        self.name = name or f"{APP_NAME}-{os.getuid()}"
        self.on_urls = on_urls
        self.server: QLocalServer | None = None
        self._sockets: list[QLocalSocket] = []
        self._buffers: dict[QLocalSocket, bytearray] = {}
        self._oversized: set[QLocalSocket] = set()
        self._stopping = False
        self._max_message = 16 * 1024 * 1024

    def notify_running(self, urls: list[str]) -> bool:
        socket = QLocalSocket()
        socket.connectToServer(self.name)
        if not socket.waitForConnected(300):
            return False
        payload = "\n".join(urls or ["__show__"]).encode("utf-8")
        socket.write(payload)
        socket.flush()
        socket.waitForBytesWritten(500)
        socket.disconnectFromServer()
        socket.deleteLater()
        return True

    def listen(self) -> bool:
        QLocalServer.removeServer(self.name)
        self.server = QLocalServer()
        if not self.server.listen(self.name):
            log.warning("could not create the single-instance socket: %s",
                        self.server.errorString())
            return False
        self.server.newConnection.connect(self._accept)
        return True

    def _accept(self) -> None:
        if self.server is None:
            return
        socket = self.server.nextPendingConnection()
        if socket is None:
            return
        self._sockets.append(socket)
        socket.readyRead.connect(lambda: self._read(socket))
        socket.disconnected.connect(lambda: self._closed(socket))

    def _read(self, socket: QLocalSocket) -> None:
        # A write can arrive in several pieces. Keep every piece until the
        # sender disconnects, or a split URL would become two bad links.
        data = bytes(socket.readAll())
        if not data:
            return
        buffer = self._buffers.setdefault(socket, bytearray())
        if len(buffer) + len(data) > self._max_message:
            # A local client must not grow memory without limit.
            log.warning("single-instance message is too large; dropping it")
            self._buffers.pop(socket, None)
            self._oversized.add(socket)
            socket.abort()
            return
        buffer.extend(data)

    def _closed(self, socket: QLocalSocket) -> None:
        # During shutdown no message is delivered: it could start analysis
        # after the window has already gone away.
        buffered = self._buffers.pop(socket, b"")
        if socket in self._sockets:
            self._sockets.remove(socket)
        oversized = socket in self._oversized
        self._oversized.discard(socket)
        if self._stopping or oversized:
            socket.deleteLater()
            return
        # Flush bytes that arrived with the disconnect, then deliver the whole
        # message once so a link list stays one batch.
        data = bytes(socket.readAll())
        raw = (bytes(buffered) + data).decode("utf-8", "replace")
        urls = [line.strip() for line in raw.splitlines() if line.strip()]
        if urls:
            self.on_urls(urls)
        socket.deleteLater()

    def stop(self) -> None:
        """Close the listener and every accepted client before Qt shuts down."""
        self._stopping = True
        self._buffers.clear()
        self._oversized.clear()
        sockets = list(self._sockets)
        self._sockets.clear()
        for socket in sockets:
            try:
                socket.abort()
                socket.deleteLater()
            except RuntimeError:  # already deleted by Qt
                pass
        server, self.server = self.server, None
        if server is not None:
            try:
                server.close()
                server.deleteLater()
            except RuntimeError:
                pass
        QLocalServer.removeServer(self.name)


# ------------------------------------------------------------------ main
def create_gui_application(argv: list[str] | None = None) -> QApplication:
    """Create the desktop QApplication with the shared identity and icon."""
    # Qt WebEngine requires shared OpenGL contexts.  The attribute must be set
    # before QApplication exists, even though the embedded browser dialog is
    # imported and created lazily on the first hCaptcha challenge.
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
    QApplication.setDesktopFileName(APP_ID)
    app = QApplication(list(argv) if argv is not None else [sys.argv[0]])
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_TITLE)
    app.setOrganizationName(APP_TITLE)
    app.setOrganizationDomain("jdlite.local")
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)
    return app


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv[:1] == ["agent"]:
        from .agent_cli import agent_main

        return agent_main(raw_argv[1:])
    parser = argparse.ArgumentParser(
        prog="jdlite",
        description=f"{APP_TITLE} — {APP_TAGLINE}",
        epilog=("Headless agent control: jdlite agent --help. LLM quick start: "
                "LLM.md beside the installed app (docs/LLM.md in the source tree)."),
    )
    parser.add_argument("urls", nargs="*", help="links, containers or files to grab")
    parser.add_argument("--check", action="store_true",
                        help="print an environment/package report and exit")
    parser.add_argument("--minimized", action="store_true", help="start hidden in the tray")
    parser.add_argument("--socket", default=None,
                        help="Unix socket path of a running headless agent")
    parser.add_argument("--theme", choices=("auto", "dark", "light"),
                        help="override the appearance for this run")
    parser.add_argument("--version", action="version", version=f"{APP_TITLE} {APP_VERSION}")
    args = parser.parse_args(argv)

    settings = load_settings()
    setup_logging(settings.log_level)
    if args.theme:
        settings.theme = args.theme

    if args.check:
        # Only go headless when there is no reachable display, otherwise the
        # tray-support line would always claim the session has none.
        if not _session_has_display():
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication([sys.argv[0]])
        app.setApplicationName(APP_NAME)
        print(environment_text(settings))
        return 0

    from .agent_api import (
        AgentError,
        AgentLock,
        active_agent_socket,
        agent_socket_path,
        rpc_call,
    )

    target_socket = active_agent_socket(args.socket)
    if target_socket is not None:
        info: dict = {}
        try:
            info = rpc_call("status", socket_path=target_socket, timeout=2.0)
        except AgentError:
            pass
        if info.get("gui_window") and info.get("show_gui_when_headless"):
            params = {"urls": list(args.urls)} if args.urls else {}
            try:
                shown = rpc_call("show_window", params,
                                 socket_path=target_socket, timeout=2.0)
            except AgentError as exc:
                print(f"{APP_TITLE} could not show the headless agent window: "
                      f"{exc.message}")
                return 1
            if not shown.get("shown") or not shown.get("gui_open"):
                print(f"{APP_TITLE} could not show the headless agent window: "
                      "the window did not open.")
                return 1
            if args.urls:
                queued = shown.get("queued", len(args.urls))
                print(f"{APP_TITLE} window shown; sent {queued} link(s) to it "
                      "(the headless agent is running).")
            else:
                print(f"{APP_TITLE} window shown (the headless agent is running).")
            return 0
        stop_cmd = "jdlite agent call shutdown"
        serve_cmd = "jdlite agent serve"
        if target_socket != agent_socket_path():
            socket_arg = shlex.quote(str(target_socket))
            stop_cmd += f" --socket {socket_arg}"
            serve_cmd += f" --socket {socket_arg}"
        if info.get("show_gui_when_headless") and not info.get("gui_window"):
            print(f"{APP_TITLE} headless agent is running without a window. "
                  f"Stop it with `{stop_cmd}`, then start "
                  f"`{serve_cmd}` again to open the window.")
            return 1
        print(f"{APP_TITLE} headless agent is already running. "
              f"Stop it with `{stop_cmd}` before starting the GUI.")
        return 1

    app = create_gui_application()

    lock = InstanceServer(lambda urls: None)
    if lock.notify_running(args.urls):
        print(f"{APP_TITLE} is already running; sent {len(args.urls)} link(s) to it.")
        return 0
    gui_lock = AgentLock()
    try:
        gui_lock.acquire()
    except AgentError as exc:
        print(f"{APP_TITLE} cannot start: {exc.message}")
        return 1
    try:
        colors = apply_theme(app, settings.theme)
        accounts = AccountStore()
        stats = StatsTracker()
        agent_log = default_agent_log()
        manager = DownloadManager(settings, accounts, stats, agent_log=agent_log)
        grabber = LinkGrabber(settings, accounts,
                              store_path=config_dir() / GRABBER_FILE,
                              agent_log=agent_log)
        scheduler = Scheduler(ScheduleStore())
        window = MainWindow(settings, accounts, stats, manager, grabber, scheduler, colors)

        def add_urls(urls: list[str]) -> None:
            urls = [url for url in urls if url != "__show__"]
            if urls:
                window._analyze(urls)
            window._show_window()

        lock.on_urls = add_urls
        lock.listen()
        app.aboutToQuit.connect(lock.stop)

        manager.apply_speed_limit()
        if args.minimized and window._tray is not None:
            window.hide()
        else:
            window.show()
        if args.urls:
            add_urls(args.urls)

        app.setQuitOnLastWindowClosed(True)
        return app.exec()
    finally:
        gui_lock.release()


__all__ = ["InstanceServer", "create_gui_application", "environment_report",
           "environment_text", "main", "setup_logging", "data_dir"]
