"""Headless control API for agents.

``AgentAPI`` drives the same ``DownloadManager`` and ``LinkGrabber`` objects as
the window, without creating any widgets.  ``AgentServer`` exposes that API as
newline-delimited JSON on an owner-only local Unix socket.  The command-line
wrapper lives in :mod:`jdlite.agent_cli`.
"""
from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import select
import stat
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .accounts import AccountStore
from .agent_log import AgentLog, LEVELS, default_agent_log
from .config import (
    APP_NAME,
    APP_TITLE,
    APP_VERSION,
    GRABBER_FILE,
    Settings,
    config_dir,
    load_settings,
    save_settings,
)
from .destinations import folder_error
from .grabber import LinkGrabber
from .linkfilter import GrabFilter
from .manager import DownloadManager
from .models import State
from .stats import StatsTracker

log = logging.getLogger(__name__)

LOCK_FILE = "agent.lock"
AGENT_SOCKET_FILE = "agent-socket"
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
DEFAULT_RPC_TIMEOUT = 360.0
DEFAULT_WAIT_TIMEOUT = 30.0
MAX_WAIT_TIMEOUT = 300.0

_STATE_NAMES = tuple(State.LABELS)
_WAIT_TARGETS = {"grabber", "downloads", "all"}
_WAIT_ALIASES = {"grab": "grabber", "grabber": "grabber",
                 "downloads": "downloads", "queue": "downloads",
                 "all": "all"}
# Short control methods that the server also handles while a wait request is
# blocking the main loop, so a hidden agent window can be revealed meanwhile.
_CONTROL_METHODS = frozenset({"ping", "status", "show_window", "shutdown"})


class AgentError(Exception):
    """A request error with a stable machine-readable code."""

    def __init__(self, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            data["details"] = self.details
        return data


# ------------------------------------------------------------------ environment
def agent_socket_path() -> Path:
    """Default per-user Unix socket for the headless agent."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime and os.path.isabs(runtime):
        return Path(runtime) / f"{APP_NAME}-agent-{os.getuid()}.sock"
    return config_dir() / "agent.sock"


_qt_core_app = None


def ensure_qt_core():
    """Return the Qt core application, creating one if no Qt app exists.

    PyQt's ``instance()`` does not keep the C++ application alive, so this
    module keeps a strong reference for the life of the process.  Without it
    timers stop firing and LinkGrabber analysis never finishes.
    """
    global _qt_core_app
    from PyQt6.QtCore import QCoreApplication

    app = QCoreApplication.instance()
    if app is None:
        app = QCoreApplication([f"{APP_NAME}-agent"])
        app.setApplicationName(f"{APP_NAME}-agent")
    _qt_core_app = app
    return app


def gui_is_running() -> bool:
    """True when the desktop window's single-instance socket accepts a client.

    This does not create a Qt application object, so the caller can still
    choose between a headless QCoreApplication and a full QApplication.
    """
    from PyQt6.QtNetwork import QLocalSocket

    sock = QLocalSocket()
    sock.connectToServer(f"{APP_NAME}-{os.getuid()}")
    connected = bool(sock.waitForConnected(200))
    if connected:
        sock.abort()
    sock.deleteLater()
    return connected


def agent_daemon_running(socket_path: str | Path | None = None) -> bool:
    """True when a headless agent answers on *socket_path* (or the default)."""
    path = Path(socket_path) if socket_path is not None else agent_socket_path()
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.3)
    try:
        probe.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _absolute_socket_path(socket_path: str | Path) -> Path:
    path = Path(socket_path).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def agent_socket_record_path() -> Path:
    """File where a running daemon records its active socket path."""
    return config_dir() / AGENT_SOCKET_FILE


def remember_agent_socket(socket_path: str | Path) -> None:
    """Record the running daemon's socket so a plain `jdlite` can find it."""
    path = _absolute_socket_path(socket_path)
    record = agent_socket_record_path()
    tmp = record.with_name(f".{record.name}.{os.getpid()}.tmp")
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(str(path), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, record)
    except OSError:
        log.warning("could not record the agent socket path", exc_info=True)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def forget_agent_socket(socket_path: str | Path) -> None:
    """Remove the socket record if it belongs to *socket_path*."""
    path = _absolute_socket_path(socket_path)
    record = agent_socket_record_path()
    try:
        if record.read_text(encoding="utf-8").strip() != str(path):
            return
        record.unlink(missing_ok=True)
    except OSError:
        pass


def recorded_agent_socket() -> Path | None:
    """Return the socket path recorded by the running daemon, if any."""
    try:
        raw = agent_socket_record_path().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw or len(raw) > 4096:
        return None
    return Path(raw)


def active_agent_socket(socket_path: str | Path | None = None) -> Path | None:
    """Return the socket of a running agent daemon, if one answers."""
    if socket_path is not None:
        candidate = Path(socket_path).expanduser()
        return candidate if agent_daemon_running(candidate) else None
    default = agent_socket_path()
    if agent_daemon_running(default):
        return default
    recorded = recorded_agent_socket()
    if (recorded is not None and recorded != default
            and agent_daemon_running(recorded)):
        return recorded
    return None


def check_agent_socket(socket_path: str | Path | None = None) -> Path:
    """Validate a socket path without creating or removing anything.

    Raises AgentError when another agent is listening, when the path names a
    non-socket file, or when the path is too long for a Unix socket.
    """
    path = Path(socket_path) if socket_path is not None else agent_socket_path()
    try:
        encoded = os.fsencode(str(path))
    except (TypeError, ValueError) as exc:
        raise AgentError("socket_error", f"Invalid socket path: {path}") from exc
    if len(encoded) > 107:
        raise AgentError(
            "socket_error",
            f"The socket path is too long ({len(encoded)} bytes; Unix sockets allow at most 107). Use --socket with a shorter path.",
        )
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise AgentError(
            "socket_error",
            f"Could not inspect the socket path {path}: {exc}",
        ) from exc
    if not stat.S_ISSOCK(existing.st_mode):
        raise AgentError(
            "socket_conflict",
            f"Refusing to replace a file that is not a socket: {path}",
        )
    if agent_daemon_running(path):
        raise AgentError(
            "already_running",
            f"A JDLite agent is already listening on {path}.",
        )
    return path


class AgentLock:
    """Advisory lock shared by the window and the headless agent.

    Both processes write the same queue files, so only one may own a
    configuration folder at a time.  The lock is an open file description:
    it is released automatically if the process dies.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = (Path(path) if path is not None
                     else config_dir() / LOCK_FILE)
        self._fd: int | None = None

    def acquire(self) -> "AgentLock":
        if self._fd is not None:
            return self
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise AgentError(
                "lock_error",
                f"Could not open the JDLite instance lock {self.path}: {exc}",
            ) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise AgentError(
                "already_running",
                "Another JDLite window or headless agent is already using "
                "this configuration folder. Close it before starting another one.",
            ) from exc
        except OSError as exc:
            os.close(fd)
            raise AgentError(
                "lock_error",
                f"Could not lock the JDLite instance lock {self.path}: {exc}",
            ) from exc
        self._fd = fd
        return self

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "AgentLock":
        return self.acquire()

    def __exit__(self, *exc: Any) -> bool:
        self.release()
        return False


def agent_lock_held(path: str | Path | None = None) -> bool:
    """True when another process holds the configuration folder lock."""
    probe = AgentLock(path)
    try:
        probe.acquire()
    except AgentError as exc:
        return exc.code == "already_running"
    probe.release()
    return False


# ------------------------------------------------------------------ validation
def _check_keys(params: dict[str, Any], allowed: set[str]) -> None:
    extra = sorted(set(params) - set(allowed))
    if extra:
        raise AgentError(
            "invalid_params",
            f"Unknown parameter(s): {', '.join(extra)}",
            {"allowed": sorted(allowed)},
        )


def _string(params: dict[str, Any], key: str, *, required: bool = False,
            default: Any = "", allow_empty: bool = True,
            max_len: int = 8192) -> str:
    if key not in params:
        if required:
            raise AgentError("invalid_params",
                             f"Missing required parameter: {key}")
        return default
    value = params[key]
    if not isinstance(value, str):
        raise AgentError("invalid_params", f"{key} must be a string.")
    if "\x00" in value:
        raise AgentError("invalid_params", f"{key} must not contain NUL bytes.")
    if not allow_empty and not value.strip():
        raise AgentError("invalid_params", f"{key} must not be empty.")
    if len(value) > max_len:
        raise AgentError("invalid_params",
                         f"{key} is longer than {max_len} characters.")
    return value


def _boolean(params: dict[str, Any], key: str, *,
             default: bool | None = None) -> bool | None:
    if key not in params:
        return default
    value = params[key]
    if not isinstance(value, bool):
        raise AgentError("invalid_params", f"{key} must be true or false.")
    return value


def _integer(params: dict[str, Any], key: str, *, default: int | None = None,
             minimum: int | None = None, maximum: int | None = None) -> int | None:
    if key not in params:
        return default
    value = params[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise AgentError("invalid_params", f"{key} must be an integer.")
    if minimum is not None and value < minimum:
        raise AgentError("invalid_params", f"{key} must be at least {minimum}.")
    if maximum is not None and value > maximum:
        raise AgentError("invalid_params", f"{key} must be at most {maximum}.")
    return value


def _number(params: dict[str, Any], key: str, *, default: float | None = None,
            minimum: float | None = None, maximum: float | None = None
            ) -> float | None:
    if key not in params:
        return default
    value = params[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        raise AgentError("invalid_params", f"{key} must be a finite number.")
    value = float(value)
    if minimum is not None and value < minimum:
        raise AgentError("invalid_params", f"{key} must be at least {minimum}.")
    if maximum is not None and value > maximum:
        raise AgentError("invalid_params", f"{key} must be at most {maximum}.")
    return value


def _string_list(params: dict[str, Any], key: str, *, required: bool = False,
                 max_items: int = 5000, max_len: int = 8192) -> list[str]:
    if key not in params:
        if required:
            raise AgentError("invalid_params",
                             f"Missing required parameter: {key}")
        return []
    value = params[key]
    if not isinstance(value, list):
        raise AgentError("invalid_params", f"{key} must be a list of strings.")
    if len(value) > max_items:
        raise AgentError("invalid_params",
                         f"{key} has more than {max_items} entries.")
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise AgentError("invalid_params",
                             f"{key}[{index}] must be a string.")
        text = item.strip()
        if not text:
            raise AgentError("invalid_params",
                             f"{key}[{index}] must not be empty.")
        if "\x00" in text:
            raise AgentError("invalid_params",
                             f"{key}[{index}] must not contain NUL bytes.")
        if len(text) > max_len:
            raise AgentError(
                "invalid_params",
                f"{key}[{index}] is longer than {max_len} characters.")
        if text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _absolute_folder(params: dict[str, Any], key: str, *,
                     check_directory: bool = False) -> str:
    value = _string(params, key, required=True, allow_empty=False,
                    max_len=4096).strip()
    error = folder_error(value)
    if error:
        raise AgentError("invalid_params", f"{key}: {error}")
    expanded = Path(value).expanduser()
    if not expanded.is_absolute():
        raise AgentError("invalid_params",
                         f"{key} must be an absolute path.")
    target = Path(os.path.abspath(expanded))
    if (check_directory and (target.exists() or target.is_symlink())
            and not target.is_dir()):
        raise AgentError("invalid_params", f"{key} must be a directory.")
    return str(target)


# ------------------------------------------------------------------ method catalog
def _param(type_name: str, description: str, *, required: bool = False,
           default: Any = None, **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"type": type_name, "description": description}
    if required:
        data["required"] = True
    if default is not None:
        data["default"] = default
    data.update(extra)
    return data


_CONFIG_FIELDS: dict[str, dict[str, Any]] = {
    "download_dir": _param("string", "Absolute download folder (may start with ~)."),
    "folder_per_package": _param("boolean", "Put each package in its own subfolder."),
    "max_concurrent": _param("integer", "Simultaneous downloads (1-16).", minimum=1, maximum=16),
    "chunks_per_file": _param("integer", "Threads per download (1-99).", minimum=1, maximum=99),
    "max_per_host": _param("integer", "Simultaneous downloads per host (1-16).", minimum=1, maximum=16),
    "retries": _param("integer", "Retries per connection (0-20).", minimum=0, maximum=20),
    "timeout": _param("integer", "Network timeout in seconds (5-300).", minimum=5, maximum=300),
    "speed_limit_enabled": _param("boolean", "Enable the global HTTP speed limit."),
    "speed_limit_kib": _param("integer", "Speed limit in KiB/s (0-1048576).", minimum=0, maximum=1048576),
    "auto_start": _param("boolean", "Start moved links when move_to_downloads has no start value."),
    "auto_retry_failed": _param("boolean", "Automatically retry failed or errored downloads."),
    "auto_extract": _param("boolean", "Extract finished archives automatically."),
    "extract_delete_archive": _param("boolean", "Delete the archive after extraction."),
    "extract_subfolder": _param("boolean", "Extract into a folder named after the archive."),
    "probe_links": _param("boolean", "Check file links while they are grabbed."),
    "notify": _param("boolean", "Emit desktop notifications."),
    "show_gui_when_headless": _param("boolean", "Open the JDLite window when the headless agent starts. Takes effect on the next start; an open agent window hides or shows immediately."),
    "ytdlp_path": _param("string", "Path to a yt-dlp executable; empty uses PATH."),
}
_CONFIG_BOOL_FIELDS = {
    "folder_per_package", "speed_limit_enabled", "auto_start", "auto_retry_failed",
    "auto_extract",
    "extract_delete_archive", "extract_subfolder", "probe_links", "notify",
    "show_gui_when_headless",
}
_CONFIG_INT_FIELDS = {
    "max_concurrent": (1, 16),
    "chunks_per_file": (1, 99),
    "max_per_host": (1, 16),
    "retries": (0, 20),
    "timeout": (5, 300),
    "speed_limit_kib": (0, 1048576),
}

METHODS: dict[str, dict[str, Any]] = {
    "ping": {
        "summary": "Check that the headless agent is alive.",
        "params": {},
    },
    "status": {
        "summary": "Return queue counts, speed, grabber state, open challenges, whether the agent has a window and whether that window is open.",
        "params": {},
    },
    "methods": {
        "summary": "Return this method catalog.",
        "params": {},
    },
    "grab": {
        "summary": "Send URLs or local container files to the LinkGrabber. Returns at once; call wait with target 'grabber' before moving links.",
        "aliases": ["add_urls"],
        "params": {
            "urls": _param("array[string]", "Links or local files to analyze.", required=True),
        },
    },
    "wait": {
        "summary": "Pump the app until the grabber and/or download queue settles, or until timeout. A timed-out wait is not an error; inspect reached and status. stopped is true when the daemon is shutting down.",
        "params": {
            "target": _param("string", "grabber, downloads (no pending links) or all.", default="all", enum=["grabber", "downloads", "all"]),
            "timeout": _param("number", "Maximum wait in seconds (0-300).", default=30.0, minimum=0, maximum=300),
        },
    },
    "grabber_list": {
        "summary": "List grabbed packages and links, including permanent-filter state.",
        "aliases": ["list_grabber"],
        "params": {
            "limit": _param("integer", "Maximum links to return (1-5000).", default=1000, minimum=1, maximum=5000),
        },
    },
    "move_to_downloads": {
        "summary": "Move grabbed links into the download queue. Omit uids to move all links not hidden by a permanent filter.",
        "aliases": ["move"],
        "params": {
            "uids": _param("array[string]", "Grabbed link UIDs to move. Omit for all unfiltered links."),
            "include_filtered": _param("boolean", "Also move links hidden by permanent LinkGrabber filters.", default=False),
            "start": _param("boolean", "Start moved links now; false stages them as paused. Default follows settings.auto_start."),
        },
    },
    "remove_grabbed": {
        "summary": "Remove links from the LinkGrabber without downloading them.",
        "params": {
            "uids": _param("array[string]", "Grabbed link UIDs to remove.", required=True),
        },
    },
    "clear_grabber": {
        "summary": "Remove every link from the LinkGrabber. Fails while an analysis is running.",
        "params": {},
    },
    "downloads_list": {
        "summary": "List packages and links in the download queue with state, progress and errors.",
        "aliases": ["list_downloads"],
        "params": {
            "state": _param("string", "Only links in this state.", enum=list(_STATE_NAMES)),
            "uids": _param("array[string]", "Only these download link UIDs."),
            "limit": _param("integer", "Maximum links to return (1-5000).", default=1000, minimum=1, maximum=5000),
        },
    },
    "start": {
        "summary": "Start or resume all downloads, or only the links in uids.",
        "params": {
            "uids": _param("array[string]", "Download link UIDs; omit for all links."),
        },
    },
    "pause": {
        "summary": "Pause all downloads, or only the links in uids.",
        "params": {
            "uids": _param("array[string]", "Download link UIDs; omit for all links."),
        },
    },
    "stop": {
        "summary": "Stop all downloads, or only the links in uids. Partial files stay on disk. Stopped links stay Queued without an error until a later start.",
        "params": {
            "uids": _param("array[string]", "Download link UIDs; omit for all links."),
        },
    },
    "force_start": {
        "summary": "Force queued, paused, failed, offline or unverified links to start now. Omit uids to apply to all links.",
        "params": {
            "uids": _param("array[string]", "Download link UIDs; omit for all links."),
        },
    },
    "change_download_location": {
        "summary": "Move unfinished downloads to another folder with their partial and temp files. A running download pauses for the move; once its job stops, files move and a paused download resumes. moved counts links moved now, pending counts links with a running job whose move is scheduled after that job stops, and unchanged counts links already in that folder; finished, unverified, skipped and extracting links are skipped when the call runs. A pending link that finishes, skips, extracts or becomes unverified before moving, or whose move fails later, is recorded in the failure log with code location_move_failed and is not in the returned failed list. The chosen folder stays pinned; colliding names get a numbered name.",
        "aliases": ["change_location"],
        "params": {
            "uids": _param("array[string]", "Download link UIDs to move.", required=True),
            "folder": _param("string", "Absolute destination folder (may start with ~); a missing folder is created when files move or a download starts.", required=True),
        },
    },
    "remove_downloads": {
        "summary": "Remove links from the download queue. Set delete_files to also delete finished payloads.",
        "aliases": ["remove"],
        "params": {
            "uids": _param("array[string]", "Download link UIDs to remove.", required=True),
            "delete_files": _param("boolean", "Delete finished payloads too.", default=False),
        },
    },
    "remove_finished": {
        "summary": "Remove finished, skipped, unverified and offline rows from the download queue.",
        "params": {},
    },
    "clean_errors": {
        "summary": "Remove failed links and their temporary files, and sweep orphaned temp files.",
        "params": {},
    },
    "challenges": {
        "summary": "List links waiting for a captcha, browser session or file password.",
        "params": {},
    },
    "resume_challenge": {
        "summary": "Give cookie text and/or a solved captcha widget token for a challenged link, then resume it. Pass input or session.",
        "params": {
            "uid": _param("string", "Challenge link UID.", required=True),
            "input": _param("string", "Cookie text and/or captcha token (one per line). Pass input or session."),
            "session": _param("string", "Alias for input; pass one of input or session."),
        },
    },
    "resume_password": {
        "summary": "Give the file password for a password challenge and resume the link.",
        "params": {
            "uid": _param("string", "Password challenge link UID.", required=True),
            "password": _param("string", "File password.", required=True),
        },
    },
    "skip_challenge": {
        "summary": "Give up on a challenge without counting it as a download failure.",
        "params": {
            "uid": _param("string", "Challenge link UID.", required=True),
        },
    },
    "config_get": {
        "summary": "Return the safe, non-secret operational settings.",
        "params": {},
    },
    "config_set": {
        "summary": "Change one or more operational settings and persist them.",
        "params": {name: dict(spec) for name, spec in _CONFIG_FIELDS.items()},
    },
    "log_report": {
        "summary": "Report an agent, tool or plugin error/failure to the structured failure log.",
        "aliases": ["report_failure"],
        "params": {
            "message": _param("string", "What failed.", required=True),
            "level": _param("string", "Severity.", default="error", enum=list(LEVELS)),
            "tool": _param("string", "Name of the agent tool that failed (optional)."),
            "plugin": _param("string", "Name of the app plugin that failed, for example exload (optional)."),
            "code": _param("string", "Short machine-readable failure code (optional)."),
            "details": _param("object", "Extra JSON context. Keys that look like secrets are redacted."),
            "link_uid": _param("string", "Related download or grabbed link UID (optional)."),
        },
    },
    "log_query": {
        "summary": "Read failure log records in time order (newest matching records, oldest first).",
        "aliases": ["log_list"],
        "params": {
            "level": _param("string", "Exact severity filter.", enum=list(LEVELS)),
            "tool": _param("string", "Exact tool-name filter."),
            "plugin": _param("string", "Exact plugin-name filter."),
            "code": _param("string", "Exact failure-code filter."),
            "since": _param("number", "Only records at or after this Unix timestamp."),
            "limit": _param("integer", "Maximum records to return (1-1000).", default=100, minimum=1, maximum=1000),
        },
    },
    "log_clear": {
        "summary": "Delete the failure log and its rotated backups.",
        "params": {},
    },
    "show_window": {
        "summary": "Show and raise the headless agent's window when it was hidden to the tray. The show_gui_when_headless setting must be on and the daemon must have opened a window. Optional urls or local files are added to the LinkGrabber through the window.",
        "params": {
            "urls": _param("array[string]", "Optional links or local files to add to the LinkGrabber after the window is shown."),
        },
    },
    "shutdown": {
        "summary": "Stop the headless agent daemon after this response. Queue state is saved.",
        "params": {},
    },
}

_METHOD_ALIASES = {
    alias: canonical
    for canonical, spec in METHODS.items()
    for alias in spec.get("aliases", [])
}


def methods_catalog() -> dict[str, Any]:
    """JSON-safe description of every RPC method and alias."""
    return {"methods": METHODS, "aliases": dict(_METHOD_ALIASES)}


# ------------------------------------------------------------------ Qt pumping
def pump_qt(seconds: float = 0.0) -> None:
    """Process pending Qt events; when seconds > 0, keep pumping for that long."""
    from PyQt6.QtCore import QCoreApplication

    app = QCoreApplication.instance()
    if app is None:
        if seconds > 0:
            time.sleep(seconds)
        return
    if seconds <= 0:
        app.processEvents()
        return
    deadline = time.monotonic() + seconds
    while True:
        app.processEvents()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.02, remaining))


# ------------------------------------------------------------------ headless API
class AgentAPI:
    """Drive JDLite without a window.

    The object owns the queue, the grabber and the failure log.  Call
    :meth:`close` when finished so running jobs are paused and state is saved.
    """

    def __init__(self, settings: Settings | None = None,
                 accounts: AccountStore | None = None,
                 stats: StatsTracker | None = None, *,
                 manager: DownloadManager | None = None,
                 grabber: LinkGrabber | None = None,
                 agent_log: AgentLog | None = None,
                 lock: AgentLock | None = None) -> None:
        ensure_qt_core()
        self._lock = lock if lock is not None else AgentLock()
        self._lock.acquire()
        try:
            self._setup(settings, accounts, stats, manager=manager,
                        grabber=grabber, agent_log=agent_log)
        except BaseException:
            self._lock.release()
            raise

    def _setup(self, settings: Settings | None, accounts: AccountStore | None,
               stats: StatsTracker | None, *, manager: DownloadManager | None,
               grabber: LinkGrabber | None, agent_log: AgentLog | None) -> None:
        self.agent_log = agent_log if agent_log is not None else default_agent_log()
        if manager is None:
            settings = settings if settings is not None else load_settings()
            accounts = accounts if accounts is not None else AccountStore()
            stats = stats if stats is not None else StatsTracker()
            manager = DownloadManager(settings, accounts, stats,
                                      agent_log=self.agent_log)
        self.manager = manager
        self.settings = manager.settings
        self.accounts = manager.accounts
        self.stats = manager.stats
        if grabber is None:
            store_path = config_dir() / GRABBER_FILE
            try:
                # LinkGrabber.save() opens its lock beside the store file.
                store_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            grabber = LinkGrabber(
                self.settings, self.accounts,
                store_path=store_path,
                agent_log=self.agent_log,
            )
        self.grabber = grabber
        self.window: Any = None
        self.on_config_changed: Callable[[], None] | None = None
        self._closed = False
        self.stop_event: threading.Event | None = None
        self.pump_hook: Callable[[], None] | None = None
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "ping": self._ping,
            "status": self._status,
            "methods": self._methods,
            "grab": self._grab,
            "wait": self._wait,
            "grabber_list": self._grabber_list,
            "move_to_downloads": self._move_to_downloads,
            "remove_grabbed": self._remove_grabbed,
            "clear_grabber": self._clear_grabber,
            "downloads_list": self._downloads_list,
            "start": lambda params: self._control("start", params),
            "pause": lambda params: self._control("pause", params),
            "stop": lambda params: self._control("stop", params),
            "force_start": lambda params: self._control("force_start", params),
            "change_download_location": self._change_download_location,
            "remove_downloads": self._remove_downloads,
            "remove_finished": self._remove_finished,
            "clean_errors": self._clean_errors,
            "challenges": self._challenges,
            "resume_challenge": self._resume_challenge,
            "resume_password": self._resume_password,
            "skip_challenge": self._skip_challenge,
            "show_window": self._show_window,
            "config_get": self._config_get,
            "config_set": self._config_set,
            "log_report": self._log_report,
            "log_query": self._log_query,
            "log_clear": self._log_clear,
            "shutdown": self._shutdown,
        }

    # ------------------------------------------------------------------ lifecycle
    def pump(self, seconds: float = 0.0) -> None:
        """Process Qt events while the headless app runs."""
        hook = self.pump_hook
        if hook is not None:
            try:
                hook()
            except Exception:
                log.warning("agent pump hook failed", exc_info=True)
        pump_qt(seconds)

    def close(self) -> None:
        """Pause running jobs, save queue and grabber state."""
        if self._closed:
            return
        self._closed = True
        try:
            for label, action in (("grabber", self.grabber.stop),
                                  ("download queue", self.manager.shutdown)):
                try:
                    action()
                except Exception:
                    log.warning("could not close the headless %s", label,
                                exc_info=True)
        finally:
            self._lock.release()

    # ------------------------------------------------------------------ dispatch
    def dispatch(self, method: str, params: dict[str, Any] | None = None
                 ) -> dict[str, Any]:
        """Run one API method and return its JSON-safe result."""
        if not isinstance(method, str) or not method.strip():
            raise AgentError("bad_request", "method must be a non-empty string.")
        method = method.strip()
        if params is None:
            params = {}
        if not isinstance(params, dict):
            error = AgentError("invalid_params", "params must be a JSON object.")
            self._record_tool_error(method, error)
            raise error
        canonical = _METHOD_ALIASES.get(method, method)
        handler = self._handlers.get(canonical)
        try:
            if handler is None:
                raise AgentError(
                    "unknown_method",
                    f"Unknown method: {method}. Run 'jdlite agent methods' for the list.",
                    {"methods": sorted(METHODS)},
                )
            result = handler(params)
            if not isinstance(result, dict):
                result = {"result": result}
            return result
        except AgentError as exc:
            self._record_tool_error(method, exc)
            raise
        except Exception as exc:
            log.exception("agent method %s failed", method)
            error = AgentError("internal_error",
                               f"{type(exc).__name__}: {exc}")
            self._record_tool_error(method, error)
            raise error from exc

    def _record_tool_error(self, method: str, error: AgentError) -> None:
        canonical = _METHOD_ALIASES.get(method, method)
        if canonical in {"log_report", "log_query", "log_clear"}:
            return
        try:
            self.agent_log.report_tool_failure(
                method[:120], error.message, code=error.code,
                details={"details": error.details} if error.details is not None else None,
            )
        except Exception:
            log.warning("could not record failure for agent method %s", method,
                        exc_info=True)

    # ------------------------------------------------------------------ basic
    def _ping(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        return {"ok": True, "app": APP_TITLE, "version": APP_VERSION,
                "pid": os.getpid()}

    def _methods(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        return methods_catalog()

    def _status(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        counts = {name: 0 for name in _STATE_NAMES}
        links = 0
        remaining = 0
        active_speed = 0.0
        active_connections = 0
        for _package, link in self.manager.iter_links():
            links += 1
            counts[link.state] = counts.get(link.state, 0) + 1
            if link.is_pending():
                remaining += max(0, link.remaining or 0)
            if link.state == State.ACTIVE:
                active_speed += float(link.speed or 0.0)
                active_connections += int(link.connections or 0)
        return {
            "app": APP_TITLE,
            "version": APP_VERSION,
            "pid": os.getpid(),
            "running": bool(self.manager.is_running()),
            "grabber_busy": bool(self.grabber.busy),
            "packages": len(self.manager.packages),
            "links": links,
            "pending": self.manager.pending_count(),
            "active": counts.get(State.ACTIVE, 0),
            "speed": active_speed,
            "connections": active_connections,
            "remaining": remaining,
            "counts": counts,
            "grabbed_packages": len(self.grabber.packages),
            "grabbed_links": self.grabber.link_count(),
            "challenges": len(self.manager.captcha_queue()),
            "gui_window": self.window is not None,
            "gui_open": bool(self.window is not None and self.window.isVisible()),
            "show_gui_when_headless": bool(self.settings.show_gui_when_headless),
            "download_dir": self.settings.download_dir,
            "log_path": str(self.agent_log.path),
        }

    # ------------------------------------------------------------------ grabber
    def _grab(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"urls"})
        urls = _string_list(params, "urls", required=True,
                            max_items=500, max_len=8192)
        if not urls:
            raise AgentError("invalid_params", "urls must contain at least one link.")
        if self.grabber.busy:
            raise AgentError(
                "busy",
                "The LinkGrabber is already analyzing links. Call wait with target 'grabber' first.",
            )
        queued = self.grabber.add_urls(urls)
        return {"queued": queued, "grabber_busy": bool(self.grabber.busy)}

    def _grab_link_fields(self, package, link) -> list[str]:
        quality = link.meta.get("quality") if isinstance(link.meta, dict) else None
        label = str(quality.get("label") or "") if isinstance(quality, dict) else ""
        return [
            link.name, link.host, label, link.comment, link.availability,
            package.effective_folder(link), link.url,
        ]

    def _grab_filtered_uids(self) -> set[str]:
        rules: list[GrabFilter] = []
        for raw in self.settings.grabber_filters:
            if not isinstance(raw, dict):
                continue
            rule = GrabFilter.from_dict(raw)
            if rule.enabled and rule.pattern.strip():
                rules.append(rule)
        if not rules:
            return set()
        filtered: set[str] = set()
        for package in self.grabber.packages:
            package_fields = [package.name, package.comment, package.folder]
            package_hit = any(rule.matches(package_fields) for rule in rules)
            for link in package.links:
                if package_hit or any(rule.matches(self._grab_link_fields(package, link))
                                      for rule in rules):
                    filtered.add(link.uid)
        return filtered

    def _grabber_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"limit"})
        limit = _integer(params, "limit", default=1000,
                         minimum=1, maximum=5000)
        assert limit is not None
        filtered = self._grab_filtered_uids()
        total = 0
        returned = 0
        packages: list[dict[str, Any]] = []
        for package in self.grabber.packages:
            out_links: list[dict[str, Any]] = []
            for link in package.links:
                total += 1
                if returned >= limit:
                    continue
                returned += 1
                out_links.append({
                    "uid": link.uid,
                    "url": link.url,
                    "name": link.name,
                    "size": link.size,
                    "host": link.host,
                    "engine": link.engine,
                    "availability": link.availability,
                    "comment": link.comment,
                    "folder": package.effective_folder(link),
                    "filtered": link.uid in filtered,
                })
            if out_links:
                packages.append({
                    "uid": package.uid,
                    "key": package.key,
                    "name": package.name,
                    "comment": package.comment,
                    "folder": package.folder,
                    "links": out_links,
                })
        return {
            "busy": bool(self.grabber.busy),
            "count": total,
            "returned": returned,
            "truncated": total > returned,
            "packages": packages,
        }

    def _move_to_downloads(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"uids", "include_filtered", "start"})
        include_filtered = bool(_boolean(params, "include_filtered", default=False))
        start = _boolean(params, "start", default=None)
        filtered = self._grab_filtered_uids()
        all_known = {
            link.uid
            for package in self.grabber.packages
            for link in package.links
        }
        skipped_filtered = 0
        if "uids" in params:
            requested = _string_list(params, "uids", required=True,
                                     max_items=5000, max_len=128)
            if not requested:
                raise AgentError(
                    "invalid_params",
                    "uids must not be empty; omit it to move all unfiltered links.")
            missing = [uid for uid in requested if uid not in all_known]
            if missing:
                raise AgentError(
                    "not_found",
                    f"{len(missing)} grabbed link(s) were not found.",
                    {"uids": missing[:50]},
                )
            hidden = [uid for uid in requested if uid in filtered]
            if hidden and not include_filtered:
                raise AgentError(
                    "filtered",
                    f"{len(hidden)} link(s) are hidden by a permanent LinkGrabber filter. Pass include_filtered=true to move them.",
                    {"uids": hidden[:50]},
                )
            chosen = set(requested)
        else:
            hidden = all_known & filtered
            skipped_filtered = len(hidden)
            chosen = all_known if include_filtered else all_known - hidden
        if not chosen:
            return {
                "moved": 0,
                "added": 0,
                "uids": [],
                "skipped_filtered": skipped_filtered,
                "started": False,
                "status": self._status({}),
            }
        added_total = 0
        new_uids: list[str] = []
        for package, links in self.grabber.packages_for(chosen):
            groups: dict[str, list] = {}
            for link in links:
                groups.setdefault(package.effective_folder(link), []).append(link)
            for folder, group in groups.items():
                items = [{
                    "url": link.url,
                    "name": link.name,
                    "size": link.size,
                    "host": link.host,
                    "engine": link.engine,
                    "comment": link.comment,
                    "referer": link.referer,
                    "meta": link.meta,
                } for link in group]
                _package, added, added_uids = self.manager.add_from_grab(
                    package.name, items, folder=folder, comment=package.comment)
                added_total += added
                new_uids.extend(added_uids)
        self.grabber.remove_links(chosen)
        if start is None:
            start = bool(self.settings.auto_start)
        if new_uids:
            if start:
                self.manager.start_links(new_uids)
            else:
                self.manager.pause_links(new_uids)
        return {
            "moved": len(chosen),
            "added": added_total,
            "uids": new_uids,
            "skipped_filtered": skipped_filtered,
            "started": bool(start and new_uids),
            "status": self._status({}),
        }

    def _remove_grabbed(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"uids"})
        uids = _string_list(params, "uids", required=True,
                            max_items=5000, max_len=128)
        if not uids:
            raise AgentError("invalid_params", "uids must not be empty.")
        known = {
            link.uid
            for package in self.grabber.packages
            for link in package.links
        }
        missing = [uid for uid in uids if uid not in known]
        if missing:
            raise AgentError(
                "not_found",
                f"{len(missing)} grabbed link(s) were not found.",
                {"uids": missing[:50]},
            )
        self.grabber.remove_links(set(uids))
        return {"removed": len(uids), "grabbed_links": self.grabber.link_count()}

    def _clear_grabber(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        if self.grabber.busy:
            raise AgentError(
                "busy",
                "The LinkGrabber is analyzing links. Call wait with target 'grabber' first.",
            )
        cleared = self.grabber.link_count()
        self.grabber.clear()
        return {"cleared": cleared, "grabbed_links": 0}

    # ------------------------------------------------------------------ waiting
    def _wait_ready(self, target: str) -> bool:
        if target == "grabber":
            return not self.grabber.busy
        if target == "downloads":
            return self.manager.pending_count() == 0
        return (not self.grabber.busy) and self.manager.pending_count() == 0

    def _wait(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"target", "timeout"})
        raw_target = _string(params, "target", default="all", allow_empty=False,
                             max_len=32).lower()
        target = _WAIT_ALIASES.get(raw_target)
        if target is None:
            raise AgentError("invalid_params",
                             f"target must be one of: {', '.join(sorted(_WAIT_TARGETS))}.",
                             {"allowed": sorted(_WAIT_TARGETS)})
        timeout = _number(params, "timeout", default=DEFAULT_WAIT_TIMEOUT,
                          minimum=0, maximum=MAX_WAIT_TIMEOUT)
        assert timeout is not None
        started = time.monotonic()
        deadline = started + timeout
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                break
            self.pump()
            self.manager.tick()
            ready = self._wait_ready(target)
            if ready:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.pump(min(0.02, remaining))
        ready = self._wait_ready(target)
        stopped = self.stop_event is not None and self.stop_event.is_set()
        return {
            "reached": bool(ready),
            "stopped": bool(stopped),
            "target": target,
            "waited": round(time.monotonic() - started, 3),
            "status": self._status({}),
        }

    # ------------------------------------------------------------------ downloads
    def _downloads_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"state", "uids", "limit"})
        state = None
        if "state" in params:
            state = _string(params, "state", required=True, allow_empty=False,
                            max_len=32)
            if state not in State.LABELS:
                raise AgentError("invalid_params",
                                 f"state must be one of: {', '.join(_STATE_NAMES)}.",
                                 {"allowed": list(_STATE_NAMES)})
        wanted = None
        if "uids" in params:
            wanted = set(_string_list(params, "uids", required=True,
                                      max_items=5000, max_len=128))
        limit = _integer(params, "limit", default=1000,
                         minimum=1, maximum=5000)
        assert limit is not None
        total = 0
        returned = 0
        packages: list[dict[str, Any]] = []
        for package in self.manager.packages:
            out_links: list[dict[str, Any]] = []
            for link in package.links:
                if state is not None and link.state != state:
                    continue
                if wanted is not None and link.uid not in wanted:
                    continue
                total += 1
                if returned >= limit:
                    continue
                returned += 1
                out_links.append({
                    "uid": link.uid,
                    "url": link.url,
                    "name": link.name,
                    "size": link.size,
                    "downloaded": link.downloaded,
                    "remaining": link.remaining,
                    "progress": link.progress,
                    "eta": link.eta,
                    "state": link.state,
                    "state_label": State.label(link.state),
                    "host": link.host,
                    "engine": link.engine,
                    "path": link.path,
                    "folder": link.folder,
                    "error": link.error,
                    "comment": link.comment,
                    "priority": link.priority,
                    "speed": link.speed,
                    "connections": link.connections,
                    "extraction_failed": link.extraction_failed,
                    "extraction_error": link.extraction_error,
                })
            if out_links:
                packages.append({
                    "uid": package.uid,
                    "name": package.name,
                    "comment": package.comment,
                    "folder": package.folder,
                    "enabled": bool(package.enabled),
                    "links": out_links,
                })
        return {
            "count": total,
            "returned": returned,
            "truncated": total > returned,
            "packages": packages,
        }

    def _require_download_uids(self, uids: list[str]) -> None:
        missing = [uid for uid in uids if self.manager.lookup(uid) is None]
        if missing:
            raise AgentError(
                "not_found",
                f"{len(missing)} download link(s) were not found.",
                {"uids": missing[:50]},
            )

    def _control(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"uids"})
        uids: list[str] | None = None
        if "uids" in params:
            uids = _string_list(params, "uids", required=True,
                                max_items=5000, max_len=128)
            if not uids:
                raise AgentError(
                    "invalid_params",
                    "uids must not be empty; omit it to affect all links.")
            self._require_download_uids(uids)
        global_scope = uids is None
        if action == "start":
            if uids is None:
                self.manager.start_all()
            else:
                self.manager.start_links(uids)
        elif action == "pause":
            if uids is None:
                self.manager.pause_all()
            else:
                self.manager.pause_links(uids)
        elif action == "stop":
            if uids is None:
                self.manager.stop_all()
            else:
                self.manager.stop_links(uids)
        elif action == "force_start":
            if uids is None:
                uids = [link.uid for _package, link in self.manager.iter_links()]
            if uids:
                self.manager.force_start(uids)
        if uids is None:
            affected = sum(len(package.links) for package in self.manager.packages)
        else:
            affected = len(uids)
        return {
            "action": action,
            "all": global_scope,
            "affected": affected,
            "status": self._status({}),
        }

    def _change_download_location(self, params: dict[str, Any]
                                  ) -> dict[str, Any]:
        _check_keys(params, {"uids", "folder"})
        uids = _string_list(params, "uids", required=True,
                            max_items=5000, max_len=128)
        if not uids:
            raise AgentError("invalid_params", "uids must not be empty.")
        self._require_download_uids(uids)
        folder = _absolute_folder(params, "folder", check_directory=True)
        outcomes: dict[str, str] = {}
        self.manager.change_link_location(uids, folder, outcomes=outcomes)
        grouped: dict[str, list[str]] = {
            "moved": [], "pending": [], "unchanged": [],
            "failed": [], "skipped": [],
        }
        for uid in uids:
            outcome = outcomes.get(uid, "skipped")
            grouped.get(outcome, grouped["skipped"]).append(uid)
        return {
            "moved": len(grouped["moved"]),
            "pending": len(grouped["pending"]),
            "unchanged": len(grouped["unchanged"]),
            "requested": len(uids),
            "folder": folder,
            "failed": grouped["failed"],
            "skipped": grouped["skipped"],
            "status": self._status({}),
        }

    def _remove_downloads(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"uids", "delete_files"})
        uids = _string_list(params, "uids", required=True,
                            max_items=5000, max_len=128)
        if not uids:
            raise AgentError("invalid_params", "uids must not be empty.")
        self._require_download_uids(uids)
        delete_files = bool(_boolean(params, "delete_files", default=False))
        self.manager.remove_links(uids, delete_files=delete_files)
        return {"removed": len(uids), "delete_files": delete_files,
                "status": self._status({})}

    def _remove_finished(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        removed = self.manager.remove_finished()
        return {"removed": removed, "status": self._status({})}

    def _clean_errors(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        report = self.manager.clean_errors()
        remaining = list(report.remaining)
        if remaining:
            try:
                self.agent_log.report(
                    f"{len(remaining)} temporary file(s) could not be removed",
                    level="warning", origin="app", code="cleanup_incomplete",
                    details={"remaining": remaining[:50]},
                )
            except Exception:
                log.warning("could not record cleanup failure", exc_info=True)
        return {
            "failed_links": report.failed_links,
            "orphan_files": report.orphan_files,
            "remaining": remaining,
            "status": self._status({}),
        }

    # ------------------------------------------------------------------ challenges
    def _challenge_entry(self, params: dict[str, Any]):
        uid = _string(params, "uid", required=True, allow_empty=False,
                      max_len=128).strip()
        entry = next((item for item in self.manager.captcha_queue()
                      if item.uid == uid), None)
        if entry is None:
            raise AgentError("not_found",
                             "No challenge is waiting for that link.",
                             {"uid": uid})
        return entry

    def _challenges(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        entries = [{
            "uid": entry.uid,
            "name": entry.name,
            "url": entry.url,
            "reason": entry.reason,
            "provider": entry.provider,
            "detected": entry.detected,
            "opened": bool(entry.opened),
            "kind": entry.kind,
        } for entry in self.manager.captcha_queue()]
        return {"challenges": entries, "count": len(entries)}

    def _resume_challenge(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"uid", "input", "session"})
        entry = self._challenge_entry(params)
        if "input" in params and "session" in params:
            first = _string(params, "input", allow_empty=False, max_len=200000)
            second = _string(params, "session", allow_empty=False, max_len=200000)
            if first != second:
                raise AgentError("invalid_params",
                                 "Pass either input or session, not both.")
            text = first
        elif "input" in params:
            text = _string(params, "input", required=True, allow_empty=False,
                           max_len=200000)
        elif "session" in params:
            text = _string(params, "session", required=True, allow_empty=False,
                           max_len=200000)
        else:
            raise AgentError("invalid_params", "Missing required parameter: input")
        if entry.kind == "password":
            raise AgentError("conflict",
                             "That challenge needs a file password. Use resume_password.",
                             {"uid": entry.uid})
        problem = self.manager.resume_challenge(entry.uid, text)
        if problem:
            raise AgentError("invalid_input", problem)
        return {"resumed": entry.uid, "status": self._status({})}

    def _resume_password(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"uid", "password"})
        entry = self._challenge_entry(params)
        password = _string(params, "password", required=True, allow_empty=False,
                           max_len=200)
        if entry.kind != "password":
            raise AgentError("conflict",
                             "That challenge needs a session, not a file password.",
                             {"uid": entry.uid})
        problem = self.manager.resume_password(entry.uid, password)
        if problem:
            raise AgentError("invalid_input", problem)
        return {"resumed": entry.uid, "status": self._status({})}

    def _skip_challenge(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"uid"})
        entry = self._challenge_entry(params)
        if not self.manager.skip_challenge(entry.uid):
            raise AgentError("conflict",
                             "That challenge could not be skipped.",
                             {"uid": entry.uid})
        return {"skipped": entry.uid, "status": self._status({})}

    # ------------------------------------------------------------------ window
    def _show_window(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"urls"})
        urls: list[str] = []
        if "urls" in params:
            urls = _string_list(params, "urls", required=True,
                                max_items=500, max_len=8192)
            if not urls:
                raise AgentError("invalid_params",
                                 "urls must contain at least one link.")
        if not self.settings.show_gui_when_headless:
            raise AgentError(
                "gui_disabled",
                "The headless agent is not allowed to show its window. Turn on "
                "'Show the window while the headless agent runs' in Settings, "
                "then restart 'jdlite agent serve'.",
            )
        if self.window is None:
            raise AgentError(
                "gui_unavailable",
                "This headless agent was started without a window. Stop it with "
                "'jdlite agent call shutdown', then start 'jdlite agent serve' "
                "again with the setting on.",
            )
        restore = getattr(self.window, "show_window", None)
        if not callable(restore):
            restore = getattr(self.window, "_show_window", None)
        if callable(restore):
            restore()
        else:
            self.window.showNormal()
            self.window.raise_()
            self.window.activateWindow()
        result: dict[str, Any] = {
            "shown": True,
            "gui_open": bool(self.window.isVisible()),
        }
        if urls:
            analyze = getattr(self.window, "_analyze", None)
            if callable(analyze):
                analyze(urls)
                result["queued"] = len(urls)
            else:
                result["queued"] = self.grabber.add_urls(urls)
        return result

    # ------------------------------------------------------------------ settings
    def _settings_summary(self) -> dict[str, Any]:
        settings = self.settings
        return {
            "download_dir": settings.download_dir,
            "folder_per_package": bool(settings.folder_per_package),
            "max_concurrent": settings.max_concurrent,
            "chunks_per_file": settings.chunks_per_file,
            "max_per_host": settings.max_per_host,
            "retries": settings.retries,
            "timeout": settings.timeout,
            "speed_limit_enabled": bool(settings.speed_limit_enabled),
            "speed_limit_kib": settings.speed_limit_kib,
            "auto_start": bool(settings.auto_start),
            "auto_retry_failed": bool(settings.auto_retry_failed),
            "auto_extract": bool(settings.auto_extract),
            "extract_delete_archive": bool(settings.extract_delete_archive),
            "extract_subfolder": bool(settings.extract_subfolder),
            "probe_links": bool(settings.probe_links),
            "notify": bool(settings.notify),
            "show_gui_when_headless": bool(settings.show_gui_when_headless),
            "ytdlp_path": settings.ytdlp_path,
            "auto_move_extensions": list(settings.auto_move_extensions),
            "auto_move_extensions_invalid": bool(settings.auto_move_extensions_invalid),
            "crawler_rules": len(settings.crawler_rules),
            "packagizer_rules": len(settings.packagizer_rules),
            "grabber_filters": len(settings.grabber_filters),
            "proxy_configured": bool(settings.proxy),
            "clipboard_monitor": bool(settings.clipboard_monitor),
        }

    def _config_get(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        return {"settings": self._settings_summary()}

    def _config_set(self, params: dict[str, Any]) -> dict[str, Any]:
        if not params:
            raise AgentError("invalid_params",
                             "Pass at least one setting to change.",
                             {"allowed": sorted(_CONFIG_FIELDS)})
        unknown = sorted(set(params) - set(_CONFIG_FIELDS))
        if unknown:
            raise AgentError(
                "invalid_params",
                f"Unknown or read-only config field(s): {', '.join(unknown)}",
                {"allowed": sorted(_CONFIG_FIELDS)},
            )
        updates: dict[str, Any] = {}
        for key, value in params.items():
            if key in _CONFIG_BOOL_FIELDS:
                if not isinstance(value, bool):
                    raise AgentError("invalid_params",
                                     f"{key} must be true or false.")
                updates[key] = value
            elif key in _CONFIG_INT_FIELDS:
                low, high = _CONFIG_INT_FIELDS[key]
                if isinstance(value, bool) or not isinstance(value, int):
                    raise AgentError("invalid_params",
                                     f"{key} must be an integer.")
                if value < low or value > high:
                    raise AgentError("invalid_params",
                                     f"{key} must be between {low} and {high}.")
                updates[key] = value
            elif key == "download_dir":
                if not isinstance(value, str) or not value.strip():
                    raise AgentError("invalid_params",
                                     "download_dir must be a non-empty string.")
                if "\x00" in value:
                    raise AgentError("invalid_params",
                                     "download_dir must not contain NUL bytes.")
                expanded = Path(value.strip()).expanduser()
                if not expanded.is_absolute():
                    raise AgentError("invalid_params",
                                     "download_dir must be an absolute path.")
                updates[key] = str(expanded)
            elif key == "ytdlp_path":
                if not isinstance(value, str):
                    raise AgentError("invalid_params", "ytdlp_path must be a string.")
                if "\x00" in value:
                    raise AgentError("invalid_params",
                                     "ytdlp_path must not contain NUL bytes.")
                if len(value) > 4096:
                    raise AgentError("invalid_params",
                                     "ytdlp_path is longer than 4096 characters.")
                updates[key] = value.strip()
        for key, value in updates.items():
            setattr(self.settings, key, value)
        save_settings(self.settings)
        if {"download_dir", "folder_per_package"} & set(updates):
            self.manager.sync_download_dir()
        if {"speed_limit_enabled", "speed_limit_kib"} & set(updates):
            self.manager.apply_speed_limit()
        if "auto_retry_failed" in updates:
            self.manager.set_auto_retry_enabled(self.settings.auto_retry_failed)
        if self.on_config_changed is not None:
            try:
                self.on_config_changed()
            except Exception:
                log.warning("agent config change callback failed", exc_info=True)
        return {"updated": sorted(updates), "settings": self._settings_summary()}

    # ------------------------------------------------------------------ failure log
    def _log_report(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"message", "level", "tool", "plugin", "code",
                             "details", "link_uid"})
        message = _string(params, "message", required=True, allow_empty=False,
                          max_len=8000)
        level = _string(params, "level", default="error", allow_empty=False,
                        max_len=20).strip().lower()
        if level not in LEVELS:
            raise AgentError("invalid_params",
                             f"level must be one of: {', '.join(LEVELS)}.",
                             {"allowed": list(LEVELS)})
        tool = _string(params, "tool", max_len=120).strip()
        plugin = _string(params, "plugin", max_len=120).strip()
        code = _string(params, "code", max_len=80).strip()
        link_uid = _string(params, "link_uid", max_len=80).strip()
        details = params.get("details") if "details" in params else None
        origin = "plugin" if plugin else ("tool" if tool else "agent")
        try:
            record = self.agent_log.report(
                message, level=level, origin=origin, tool=tool, plugin=plugin,
                code=code, details=details, link_uid=link_uid,
            )
        except ValueError as exc:
            raise AgentError("invalid_params", str(exc)) from exc
        except OSError as exc:
            raise AgentError(
                "log_write_failed",
                f"Could not write the agent log at {self.agent_log.path}: {exc}",
            ) from exc
        return {"record": record}

    def _log_query(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, {"level", "tool", "plugin", "code", "since", "limit"})
        level = None
        if "level" in params:
            level = _string(params, "level", required=True, allow_empty=False,
                            max_len=20).strip().lower()
            if level not in LEVELS:
                raise AgentError("invalid_params",
                                 f"level must be one of: {', '.join(LEVELS)}.",
                                 {"allowed": list(LEVELS)})
        tool = None
        if "tool" in params:
            tool = _string(params, "tool", required=True, allow_empty=False,
                           max_len=120)
        plugin = None
        if "plugin" in params:
            plugin = _string(params, "plugin", required=True, allow_empty=False,
                             max_len=120)
        code = None
        if "code" in params:
            code = _string(params, "code", required=True, allow_empty=False,
                           max_len=80)
        since = _number(params, "since", minimum=0)
        limit = _integer(params, "limit", default=100, minimum=1, maximum=1000)
        assert limit is not None
        try:
            records = self.agent_log.query(
                level=level, tool=tool, plugin=plugin, code=code,
                since=since, limit=limit,
            )
        except ValueError as exc:
            raise AgentError("invalid_params", str(exc)) from exc
        return {"records": records, "count": len(records),
                "path": str(self.agent_log.path)}

    def _log_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        try:
            removed = self.agent_log.clear()
        except OSError as exc:
            raise AgentError(
                "log_write_failed",
                f"Could not clear the agent log at {self.agent_log.path}: {exc}",
            ) from exc
        return {"cleared": True, "removed_files": removed,
                "path": str(self.agent_log.path)}

    def _shutdown(self, params: dict[str, Any]) -> dict[str, Any]:
        _check_keys(params, set())
        return {"stopping": True}


# ------------------------------------------------------------------ local server
class AgentServer:
    """Newline-delimited JSON RPC server on a local Unix socket."""

    def __init__(self, api: AgentAPI, socket_path: str | Path | None = None
                 ) -> None:
        self.api = api
        self.socket_path = (Path(socket_path) if socket_path is not None
                            else agent_socket_path())
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._owns_socket = False
        self._request_depth = 0

    @property
    def listening(self) -> bool:
        return self._sock is not None

    def start(self) -> "AgentServer":
        if self._sock is not None:
            return self
        path = check_agent_socket(self.socket_path)
        self.socket_path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AgentError(
                "socket_error",
                f"Could not create the socket folder {path.parent}: {exc}",
            ) from exc
        try:
            existing = path.lstat()
        except FileNotFoundError:
            existing = None
        except OSError as exc:
            raise AgentError("socket_error",
                             f"Could not inspect the socket path {path}: {exc}") from exc
        if existing is not None:
            # A previous probe confirmed this is an unconnected socket file.
            try:
                path.unlink()
            except OSError as exc:
                raise AgentError(
                    "socket_error",
                    f"Could not remove the stale socket {path}: {exc}",
                ) from exc
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            self._owns_socket = True
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            sock.listen(16)
            sock.settimeout(0.05)
        except OSError as exc:
            sock.close()
            if self._owns_socket:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                self._owns_socket = False
            raise AgentError("socket_error",
                             f"Could not listen on {path}: {exc}") from exc
        self._sock = sock
        self._stop.clear()
        return self

    def request_stop(self) -> None:
        """Ask serve_forever() to return after the current request."""
        self._stop.set()

    def stop(self) -> None:
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._owns_socket:
            try:
                if stat.S_ISSOCK(self.socket_path.lstat().st_mode):
                    self.socket_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._owns_socket = False

    def _record_request_error(self, method: str, error: AgentError) -> None:
        try:
            self.api.agent_log.report_tool_failure(
                (method or "agent.server")[:120], error.message,
                code=error.code,
                details={"details": error.details} if error.details is not None else None,
            )
        except Exception:
            log.warning("could not record a request error", exc_info=True)

    @staticmethod
    def _encode(payload: dict[str, Any]) -> bytes:
        return (json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                + "\n").encode("utf-8")

    def process_request(self, raw: bytes, *,
                        allowed_methods: frozenset[str] | None = None) -> bytes:
        """Turn one raw request line into one encoded response line."""
        dispatched = False
        canonical = ""
        method: Any = ""
        try:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise AgentError("bad_request",
                                 "Request is not valid UTF-8.") from exc
            try:
                obj = json.loads(text)
            except ValueError as exc:
                raise AgentError("bad_request",
                                 "Request is not valid JSON.") from exc
            if not isinstance(obj, dict):
                raise AgentError("bad_request",
                                 "Request must be a JSON object.")
            method = obj.get("method")
            params = obj.get("params", {})
            if not isinstance(method, str) or not method.strip():
                raise AgentError("bad_request",
                                 "method must be a non-empty string.")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise AgentError("invalid_params",
                                 "params must be a JSON object.")
            canonical = _METHOD_ALIASES.get(method.strip(), method.strip())
            if allowed_methods is not None and canonical not in allowed_methods:
                raise AgentError(
                    "busy",
                    "The agent is busy with a long request. Retry after it finishes.",
                )
            dispatched = True
            self._request_depth += 1
            try:
                result = self.api.dispatch(method, params)
            finally:
                self._request_depth -= 1
            response: dict[str, Any] = {"ok": True, "result": result}
        except AgentError as exc:
            response = {"ok": False, "error": exc.to_dict()}
            if not dispatched:
                self._record_request_error(
                    method if isinstance(method, str) else "", exc)
        except Exception as exc:
            log.exception("agent server request failed")
            error = AgentError("internal_error", f"{type(exc).__name__}: {exc}")
            response = {"ok": False, "error": error.to_dict()}
            if not dispatched:
                self._record_request_error(
                    method if isinstance(method, str) else "", error)
        data = self._encode(response)
        if len(data) > MAX_RESPONSE_BYTES:
            error = AgentError(
                "response_too_large",
                f"The response is larger than {MAX_RESPONSE_BYTES} bytes. Use filters or a smaller limit.",
            )
            data = self._encode({"ok": False, "error": error.to_dict()})
        if dispatched and canonical == "shutdown":
            self._stop.set()
        return data

    def _handle_connection(self, conn: socket.socket, *,
                           allowed_methods: frozenset[str] | None = None) -> None:
        with conn:
            try:
                conn.settimeout(0.25)
            except OSError:
                return
            chunks: list[bytes] = []
            total = 0
            oversized = False
            timed_out = False
            deadline = time.monotonic() + 5.0
            try:
                while True:
                    if self._stop.is_set():
                        return
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    try:
                        chunk = conn.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    newline = chunk.find(b"\n")
                    if newline >= 0:
                        piece = chunk[:newline]
                        total += len(piece)
                        if total > MAX_REQUEST_BYTES:
                            oversized = True
                        else:
                            chunks.append(piece)
                        break
                    total += len(chunk)
                    if total > MAX_REQUEST_BYTES:
                        oversized = True
                        break
                    chunks.append(chunk)
            except OSError:
                return
            if oversized:
                error = AgentError(
                    "bad_request",
                    f"Request is larger than {MAX_REQUEST_BYTES} bytes.")
                self._record_request_error("", error)
                data = self._encode({"ok": False, "error": error.to_dict()})
            elif timed_out:
                error = AgentError("bad_request",
                                   "Timed out while reading the request.")
                self._record_request_error("", error)
                data = self._encode({"ok": False, "error": error.to_dict()})
            else:
                raw = b"".join(chunks)
                if not raw.strip():
                    return
                data = self.process_request(
                    raw, allowed_methods=allowed_methods)
            try:
                conn.sendall(data)
            except OSError:
                pass

    def _pump_control(self) -> None:
        """Service short control requests while a wait request blocks the loop."""
        if self._request_depth <= 0:
            return
        while True:
            sock = self._sock
            if sock is None or self._stop.is_set():
                return
            try:
                readable, _, _ = select.select([sock], [], [], 0)
            except (OSError, ValueError):
                return
            if not readable:
                return
            try:
                conn, _address = sock.accept()
            except (socket.timeout, BlockingIOError):
                return
            except OSError as exc:
                if not self._stop.is_set() and self._sock is not None:
                    log.warning(
                        "agent socket accept failed while pumping: %s", exc)
                return
            self._handle_connection(conn, allowed_methods=_CONTROL_METHODS)

    def serve_forever(self) -> None:
        """Accept requests until request_stop(), stop(), or RPC shutdown."""
        if self._sock is None:
            raise RuntimeError("AgentServer.start() must be called first")
        self.api.stop_event = self._stop
        self.api.pump_hook = self._pump_control
        try:
            while not self._stop.is_set():
                try:
                    self.api.pump()
                except Exception:
                    log.warning("Qt event pumping failed in the agent loop",
                                exc_info=True)
                sock = self._sock
                if sock is None:
                    break
                try:
                    conn, _address = sock.accept()
                except socket.timeout:
                    continue
                except OSError as exc:
                    if self._stop.is_set() or self._sock is None:
                        break
                    log.warning("agent socket accept failed: %s", exc)
                    time.sleep(0.1)
                    continue
                self._handle_connection(conn)
        finally:
            self.api.pump_hook = None
            self.api.stop_event = None


# ------------------------------------------------------------------ client
def rpc_call(method: str, params: dict[str, Any] | None = None, *,
             socket_path: str | Path | None = None,
             timeout: float = DEFAULT_RPC_TIMEOUT) -> dict[str, Any]:
    """Send one request to a running agent daemon and return its result."""
    path = Path(socket_path) if socket_path is not None else agent_socket_path()
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not math.isfinite(timeout) or timeout <= 0:
        raise AgentError("invalid_params",
                         "timeout must be a positive number of seconds.")
    timeout = float(timeout)
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise AgentError("invalid_params", "params must be a JSON object.")
    payload = (json.dumps({"method": method, "params": params},
                          ensure_ascii=False).encode("utf-8") + b"\n")
    if len(payload) > MAX_REQUEST_BYTES:
        raise AgentError("bad_request",
                         f"Request is larger than {MAX_REQUEST_BYTES} bytes.")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(2.0)
        try:
            sock.connect(str(path))
        except OSError as exc:
            raise AgentError(
                "connection_error",
                f"Cannot connect to the JDLite agent at {path}: {exc}. Start it with: jdlite agent serve",
            ) from exc
        sock.settimeout(timeout)
        try:
            sock.sendall(payload)
            buffer = bytearray()
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                newline = chunk.find(b"\n")
                if newline >= 0:
                    buffer.extend(chunk[:newline])
                    break
                buffer.extend(chunk)
                if len(buffer) > MAX_RESPONSE_BYTES:
                    raise AgentError(
                        "response_too_large",
                        f"The response is larger than {MAX_RESPONSE_BYTES} bytes.",
                    )
            if len(buffer) > MAX_RESPONSE_BYTES:
                raise AgentError(
                    "response_too_large",
                    f"The response is larger than {MAX_RESPONSE_BYTES} bytes.",
                )
        except socket.timeout as exc:
            raise AgentError(
                "timeout",
                f"No response from the JDLite agent within {timeout:g} s.",
            ) from exc
        except OSError as exc:
            raise AgentError("connection_error",
                             f"Lost the connection to the JDLite agent: {exc}") from exc
    finally:
        sock.close()
    if not buffer:
        raise AgentError("connection_error",
                         "The JDLite agent closed the connection without a response.")
    try:
        response = json.loads(bytes(buffer).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AgentError("bad_response",
                         "The JDLite agent sent a response that is not valid JSON.") from exc
    if not isinstance(response, dict):
        raise AgentError("bad_response",
                         "The JDLite agent sent a malformed response.")
    if response.get("ok"):
        result = response.get("result")
        return result if isinstance(result, dict) else {"result": result}
    error = response.get("error")
    if not isinstance(error, dict):
        error = {}
    raise AgentError(
        str(error.get("code") or "error"),
        str(error.get("message") or "The JDLite agent request failed."),
        error.get("details"),
    )


__all__ = [
    "AgentAPI",
    "AgentError",
    "AgentLock",
    "AgentServer",
    "AGENT_SOCKET_FILE",
    "DEFAULT_RPC_TIMEOUT",
    "DEFAULT_WAIT_TIMEOUT",
    "LOCK_FILE",
    "MAX_REQUEST_BYTES",
    "MAX_RESPONSE_BYTES",
    "METHODS",
    "active_agent_socket",
    "agent_daemon_running",
    "agent_lock_held",
    "agent_socket_path",
    "agent_socket_record_path",
    "check_agent_socket",
    "forget_agent_socket",
    "recorded_agent_socket",
    "remember_agent_socket",
    "ensure_qt_core",
    "gui_is_running",
    "methods_catalog",
    "pump_qt",
    "rpc_call",
]
