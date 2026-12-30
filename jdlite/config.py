"""Paths, application metadata and the persisted settings object."""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .automove import parse_extensions
from .crawler_rules import MAX_RULES

APP_NAME = "jdlite"
APP_TITLE = "JDLite"
APP_VERSION = "1.5.0"
APP_TAGLINE = "Native Qt download manager"
APP_ID = "org.jdlite.JDLite"
APP_AUTHOR = "kimodelle"
APP_INSPIRATION = "JDownloader"

PYQT6_MISSING_HINT = (
    "JDLite needs PyQt6. Install it with:\n"
    "  Debian/Ubuntu/Linux Mint: sudo apt install python3-pyqt6\n"
    "  Artix/Arch: sudo pacman -S python-pyqt6\n"
    "  Virtual environment: python3 -m pip install PyQt6"
)


def is_pyqt6_import_error(exc: BaseException) -> bool:
    """True when an ImportError comes from a missing or broken PyQt6."""
    name = getattr(exc, "name", "") or ""
    text = str(exc)
    if (name == "PyQt6" or name.startswith("PyQt6.")
            or "PyQt6" in text or "libQt6" in text):
        return True
    tb = exc.__traceback__
    while tb is not None:
        module = tb.tb_frame.f_globals.get("__name__", "") or ""
        filename = (tb.tb_frame.f_code.co_filename or "").replace("\\", "/")
        if (module == "PyQt6" or module.startswith("PyQt6.")
                or "/PyQt6/" in filename or filename.endswith("/PyQt6.py")):
            return True
        tb = tb.tb_next
    return False


# --------------------------------------------------------------------------- paths
def _xdg(env: str, fallback: str) -> Path:
    value = os.environ.get(env, "")
    if value and os.path.isabs(value):
        return Path(value)
    return Path(os.path.expanduser(fallback))


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", "~/.config") / APP_NAME


def data_dir() -> Path:
    return _xdg("XDG_DATA_HOME", "~/.local/share") / APP_NAME


def cache_dir() -> Path:
    return _xdg("XDG_CACHE_HOME", "~/.cache") / APP_NAME


def log_dir() -> Path:
    return cache_dir() / "logs"


def user_downloads_dir() -> Path:
    """Read XDG_DOWNLOAD_DIR from user-dirs.dirs, falling back to ~/Downloads."""
    config = _xdg("XDG_CONFIG_HOME", "~/.config") / "user-dirs.dirs"
    try:
        for line in config.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line.startswith("XDG_DOWNLOAD_DIR="):
                continue
            raw = line.split("=", 1)[1].strip().strip('"')
            raw = raw.replace("$HOME", os.path.expanduser("~"))
            if os.path.isabs(raw):
                return Path(raw)
    except OSError:
        pass
    return Path(os.path.expanduser("~/Downloads"))


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

CONFIG_FILE = "settings.json"
DOWNLOADS_FILE = "downloads.json"
GRABBER_FILE = "grabber.json"
ACCOUNTS_FILE = "accounts.json"
SCHEDULE_FILE = "schedule.json"
UI_FILE = "ui.json"


def load_settings() -> "Settings":
    from .store import read_json

    data = read_json(config_dir() / CONFIG_FILE, {})
    return Settings.from_dict(data if isinstance(data, dict) else {})


def save_settings(settings: "Settings") -> None:
    from .store import write_json

    write_json(config_dir() / CONFIG_FILE, settings.to_dict())


# --------------------------------------------------------------------------- settings
def _dict_list(raw: Any) -> list[dict[str, Any]]:
    """Keep only dictionary entries from a persisted list of options."""
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw[:200] if isinstance(item, dict)]


def _password_list(raw: Any) -> list[str]:
    """Load a bounded password list from JSON or a legacy newline string."""
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, list):
        return []
    values = [str(item).replace("\r", "") for item in raw[:50]]
    return [value for value in values if value]


def _coerce(current: Any, raw: Any) -> Any:
    """Coerce a JSON value to the type of the current default."""
    try:
        if isinstance(current, bool):
            return bool(raw)
        if isinstance(current, int) and not isinstance(raw, bool):
            return int(raw)
        if isinstance(current, float):
            return float(raw)
        if isinstance(current, str):
            return str(raw)
    except (TypeError, ValueError):
        return current
    return raw


@dataclass
class Settings:
    # Files
    download_dir: str = ""
    folder_per_package: bool = True

    # Downloads
    max_concurrent: int = 3
    chunks_per_file: int = 4
    max_per_host: int = 2
    retries: int = 3
    timeout: int = 40
    user_agent: str = DEFAULT_USER_AGENT
    proxy: str = ""

    # Speed limit (KiB/s, 0 = unlimited)
    speed_limit_enabled: bool = False
    speed_limit_kib: int = 512

    # Behaviour
    auto_start: bool = True
    auto_retry_failed: bool = False
    auto_extract: bool = False
    extract_delete_archive: bool = False
    extract_subfolder: bool = True
    extract_target_dir: str = ""
    extract_passwords: list[str] = field(default_factory=list)
    reconnect_script: str = ""
    reconnect_after_errors: int = 0

    # LinkGrabber
    folder_watch_dir: str = ""
    clipboard_monitor: bool = True
    clipboard_auto_start: bool = False
    auto_move_extensions: list[str] = field(default_factory=list)
    auto_move_extensions_raw: Any = field(
        default=None, compare=False, repr=False)
    probe_links: bool = True
    grab_all_page_links: bool = False
    ytdlp_path: str = ""
    ytdlp_probe: bool = False
    use_ytdlp_extractors: bool = True
    ytdlp_cookies_browser: str = ""
    expand_playlists: bool = True
    max_crawl_links: int = 400
    grabber_views: list[dict[str, Any]] = field(default_factory=list)
    grabber_view: str = ""
    grabber_filters: list[dict[str, Any]] = field(default_factory=list)
    crawler_rules: list[dict[str, Any]] = field(default_factory=list)

    # Packagizer rules (persisted as dictionaries so old settings keep loading)
    packagizer_rules: list[dict[str, Any]] = field(default_factory=list)

    # Desktop integration
    notify: bool = True
    show_gui_when_headless: bool = False
    tray_enabled: bool = True
    close_to_tray: bool = True
    minimize_to_tray: bool = False
    theme: str = "auto"  # auto | dark | light

    # Internal
    log_level: str = "info"

    def __post_init__(self) -> None:
        raw_value = self.auto_move_extensions
        extensions, invalid = parse_extensions(raw_value)
        self.auto_move_extensions = extensions
        # A saved value that cannot be parsed is kept as raw text.  Its
        # presence is the single invalid flag: automatic moves fail closed
        # instead of turning a bad list into "move everything".
        if invalid:
            self.auto_move_extensions_raw = raw_value
        elif self.auto_move_extensions_raw is not None:
            self.auto_move_extensions_raw = None
        if not self.download_dir:
            self.download_dir = str(user_downloads_dir())

    # -- persistence -------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        raw = data.pop("auto_move_extensions_raw", None)
        if raw is not None:
            # Persist the unparsable text so a reload cannot turn it into the
            # empty, unrestricted list.
            data["auto_move_extensions"] = raw
        return data

    @property
    def auto_move_extensions_invalid(self) -> bool:
        """True when the saved extension list could not be parsed."""
        return self.auto_move_extensions_raw is not None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Settings":
        settings = cls()
        for f in fields(cls):
            if f.name in data:
                setattr(settings, f.name, _coerce(getattr(settings, f.name), data[f.name]))
        settings.packagizer_rules = _dict_list(data.get("packagizer_rules"))
        settings.grabber_views = _dict_list(data.get("grabber_views"))
        settings.grabber_filters = _dict_list(data.get("grabber_filters"))
        settings.crawler_rules = _dict_list(data.get("crawler_rules"))[:MAX_RULES]
        settings.extract_passwords = _password_list(data.get("extract_passwords"))
        raw_extensions = data.get("auto_move_extensions")
        extensions, invalid = parse_extensions(raw_extensions)
        settings.auto_move_extensions = extensions
        settings.auto_move_extensions_raw = raw_extensions if invalid else None
        if not settings.download_dir:
            settings.download_dir = str(user_downloads_dir())
        settings.max_concurrent = max(1, min(16, settings.max_concurrent))
        settings.chunks_per_file = max(1, min(99, settings.chunks_per_file))
        settings.max_per_host = max(1, min(16, settings.max_per_host))
        settings.retries = max(0, min(20, settings.retries))
        settings.speed_limit_kib = max(0, settings.speed_limit_kib)
        if settings.theme not in ("auto", "dark", "light"):
            settings.theme = "auto"
        return settings

    @property
    def speed_limit_bytes(self) -> int:
        if not self.speed_limit_enabled or self.speed_limit_kib <= 0:
            return 0
        return self.speed_limit_kib * 1024
