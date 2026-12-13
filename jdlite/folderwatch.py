"""FolderWatch: turn stable container files into LinkGrabber input.

The watcher owns one folder.  It waits until a supported file stops changing,
reads its URLs, filters the URLs against the LinkGrabber, and moves the file to
``processed`` or ``error``.  Only the top level of the folder is watched.
"""
from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QFileSystemWatcher, QObject, QTimer

from .extractor import extract_urls_from_text
from .net import unique_path

log = logging.getLogger(__name__)

FOLDER_WATCH_EXTENSIONS = frozenset({".txt", ".html", ".m3u", ".url", ".json"})
PROCESSED_DIR = "processed"
ERROR_DIR = "error"
MAX_FILE_BYTES = 8 * 1024 * 1024
STABLE_SECONDS = 2.0
SCAN_INTERVAL_MS = 1000

KnownUrls = Callable[[], set[str]]
SubmitLinks = Callable[[list[str]], None]
Logger = Callable[[str, str], None]


def read_container(path: Path, *,
                   max_bytes: int = MAX_FILE_BYTES) -> tuple[list[str], str]:
    """Read a container file and return its URLs, or an error message."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return [], f"cannot read {path.name}: {exc}"
    if size > max_bytes:
        return [], f"{path.name} is larger than {max_bytes // (1024 * 1024)} MiB"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [], f"cannot read {path.name}: {exc}"
    urls = extract_urls_from_text(text)
    if not urls:
        return [], f"no links found in {path.name}"
    return urls, ""


def fresh_urls(urls: list[str], known: set[str]) -> list[str]:
    """Keep URLs that are not already in the LinkGrabber or a queued file."""
    return [url for url in urls if url not in known]


class FolderWatch(QObject):
    """Watch one folder and hand stable container files to the LinkGrabber."""

    def __init__(
        self,
        *,
        known_urls: KnownUrls | None = None,
        submit: SubmitLinks | None = None,
        logger: Logger | None = None,
        stable_seconds: float = STABLE_SECONDS,
        scan_interval_ms: int = SCAN_INTERVAL_MS,
        clock: Callable[[], float] = time.monotonic,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._known_urls = known_urls or (lambda: set())
        self._submit = submit or (lambda _urls: None)
        self._logger = logger or (lambda _level, _message: None)
        self._stable_seconds = max(0.0, float(stable_seconds))
        self._clock = clock
        self._folder: Path | None = None
        self._pending: dict[Path, tuple[tuple[int, int], float]] = {}
        self._emitted: set[Path] = set()
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self.scan)
        self._timer = QTimer(self)
        self._timer.setInterval(max(20, int(scan_interval_ms)))
        self._timer.timeout.connect(self.scan)

    @property
    def folder(self) -> str:
        return str(self._folder) if self._folder is not None else ""

    def set_folder(self, folder: str) -> str:
        """Watch *folder*, or stop when it is empty.  Return an error string."""
        raw = (folder or "").strip()
        target: Path | None = None
        if raw:
            target = Path(raw).expanduser()
            try:
                target = target.resolve()
            except OSError:
                return f"FolderWatch folder is not available: {target}"
            if not target.is_dir():
                self._clear()
                return f"FolderWatch folder is not a directory: {target}"
        if target == self._folder:
            self._arm_watcher()
            return ""
        self._clear()
        self._folder = target
        if target is None:
            return ""
        self._timer.start()
        self.scan()
        self._arm_watcher()
        return ""

    def scan(self) -> None:
        """Check the folder for files that stopped changing."""
        if self._folder is None:
            return
        self._arm_watcher()
        try:
            entries = list(self._folder.iterdir())
        except OSError as exc:
            log.warning("FolderWatch could not list %s: %s", self._folder, exc)
            return

        current: set[Path] = set()
        for path in entries:
            try:
                if path.is_symlink() or not path.is_file():
                    continue
            except OSError:
                continue
            if path.suffix.lower() not in FOLDER_WATCH_EXTENSIONS:
                continue
            current.add(path)
            try:
                stat = path.stat()
            except OSError:
                continue
            signature = (stat.st_size, stat.st_mtime_ns)
            now = self._clock()
            pending = self._pending.get(path)
            if pending is None or pending[0] != signature:
                self._pending[path] = (signature, now)
                continue
            if path in self._emitted:
                continue
            if now - pending[1] < self._stable_seconds:
                continue
            self._emitted.add(path)
            self._process(path)

        for path in list(self._pending):
            if path not in current:
                self._pending.pop(path, None)
                self._emitted.discard(path)

    def stop(self) -> None:
        self._timer.stop()
        self._clear()

    def _arm_watcher(self) -> None:
        if self._folder is None:
            return
        path = str(self._folder)
        try:
            if path not in self._watcher.directories():
                self._watcher.addPath(path)
        except (RuntimeError, TypeError):
            pass

    def _clear(self) -> None:
        self._pending.clear()
        self._emitted.clear()
        if self._folder is not None:
            try:
                self._watcher.removePath(str(self._folder))
            except (RuntimeError, TypeError):
                pass
        self._folder = None
        self._timer.stop()

    def _process(self, path: Path) -> None:
        urls, error = read_container(path)
        if error:
            self._message("warning", f"FolderWatch: {error}")
            self._move_or_report(path, ERROR_DIR)
            return
        try:
            known = set(self._known_urls())
        except Exception:
            log.exception("FolderWatch known-URL callback failed")
            known = set()
        new = fresh_urls(urls, known)
        if not new:
            self._message("info", f"FolderWatch: {path.name} has no new links")
            self._move_or_report(path, PROCESSED_DIR)
            return
        try:
            self._submit(new)
        except Exception as exc:
            self._message("error", f"FolderWatch: could not add links from "
                                  f"{path.name}: {exc}")
            self._move_or_report(path, ERROR_DIR)
            return
        self._message("info", f"FolderWatch: added {len(new)} link(s) from "
                              f"{path.name}")
        self._move_or_report(path, PROCESSED_DIR)

    def _move_or_report(self, path: Path, subdir: str) -> bool:
        if self._move(path, subdir):
            return True
        self._message(
            "error",
            f"FolderWatch: could not move {path.name} to {subdir}/; "
            "the file stays in the watched folder.",
        )
        return False

    def _move(self, path: Path, subdir: str) -> bool:
        if self._folder is None:
            return False
        try:
            if path.is_symlink() or path.parent.resolve() != self._folder:
                return False
        except OSError:
            return False
        target_dir = self._folder / subdir
        try:
            if target_dir.is_symlink():
                log.warning("FolderWatch refuses symlink target %s", target_dir)
                return False
            target_dir.mkdir(parents=True, exist_ok=True)
            if target_dir.is_symlink() or not target_dir.is_dir():
                return False
        except OSError as exc:
            log.warning("FolderWatch could not create %s: %s", target_dir, exc)
            return False

        target = unique_path(target_dir / path.name)
        try:
            path.replace(target)
        except OSError:
            try:
                shutil.move(str(path), str(target))
            except OSError as exc:
                log.warning("FolderWatch could not move %s: %s", path, exc)
                return False
        self._pending.pop(path, None)
        self._emitted.discard(path)
        return True

    def _message(self, level: str, message: str) -> None:
        self._logger(level, message)


__all__ = [
    "ERROR_DIR",
    "FOLDER_WATCH_EXTENSIONS",
    "FolderWatch",
    "MAX_FILE_BYTES",
    "PROCESSED_DIR",
    "fresh_urls",
    "read_container",
]
