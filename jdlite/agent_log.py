"""Structured failure log for agents, tools and plugins.

Every record is one JSON object on one line.  Tools and plugins can report
problems with :func:`report_failure`, :func:`report_tool_failure` or
:func:`report_plugin_failure`; agents can read and write the same log through
the headless API.  The file is owner-only, bounded by rotation and keeps
likely secrets in ``details`` out of the file.
"""
from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import log_dir

log = logging.getLogger(__name__)

LOG_FILE = "agent-log.jsonl"
LEVELS = ("info", "warning", "error")
ORIGINS = ("agent", "tool", "plugin", "app")
_LEVEL_ALIASES = {
    "warn": "warning",
    "failure": "error",
    "fatal": "error",
    "critical": "error",
}
_SECRET_TEXT = (
    "password", "passwd", "passphrase", "token", "cookie", "secret",
    "authorization", "api_key", "api-key", "apikey",
)
_MAX_MESSAGE = 8000
_MAX_NAME = 120
_MAX_CODE = 80
_MAX_UID = 80
_MAX_DETAIL_STRING = 2000
_MAX_DETAIL_ITEMS = 50
_MAX_DETAIL_DEPTH = 5
_MAX_DETAIL_KEYS = 100


def _normalise_level(level: Any) -> str:
    value = str(level or "error").strip().lower()
    value = _LEVEL_ALIASES.get(value, value)
    if value not in LEVELS:
        raise ValueError(f"level must be one of: {', '.join(LEVELS)}")
    return value


def _clean_text(value: Any, limit: int) -> str:
    text = str(value if value is not None else "").strip()
    if len(text) > limit:
        text = text[:limit]
    return text


def _clean_message(message: Any) -> str:
    text = _clean_text(message, _MAX_MESSAGE)
    if not text:
        raise ValueError("message must not be empty")
    return text


def _secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SECRET_TEXT)


def _clean_value(value: Any, depth: int = 0) -> Any:
    """Convert a detail value to bounded JSON and redact secret-like keys."""
    if depth > _MAX_DETAIL_DEPTH:
        return "[truncated]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= _MAX_DETAIL_KEYS:
                result["..."] = "[truncated]"
                break
            key = _clean_text(raw_key, 100)
            if not key:
                continue
            if _secret_key(key):
                result[key] = "[redacted]"
            else:
                result[key] = _clean_value(item, depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        result = [_clean_value(item, depth + 1)
                  for item in list(value)[:_MAX_DETAIL_ITEMS]]
        if len(value) > _MAX_DETAIL_ITEMS:
            result.append("[truncated]")
        return result
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return value[:_MAX_DETAIL_STRING]
    if isinstance(value, (bytes, bytearray)):
        return bytes(value[:512]).decode("utf-8", "replace")
    return _clean_text(value, _MAX_DETAIL_STRING)


def _timestamp() -> tuple[float, str]:
    now = time.time()
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")
    return round(now, 3), stamp


class AgentLog:
    """Append-only JSON Lines log with rotation and filtered queries."""

    def __init__(self, path: str | Path | None = None, *,
                 max_bytes: int = 2 * 1024 * 1024, backup_count: int = 2):
        self.path = Path(path) if path is not None else log_dir() / LOG_FILE
        self.max_bytes = max(0, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ files
    def _files_newest_first(self) -> list[Path]:
        files = [self.path]
        files.extend(
            self.path.with_name(f"{self.path.name}.{index}")
            for index in range(1, self.backup_count + 1)
        )
        return files

    def _lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def _rotate_locked(self, incoming: int) -> None:
        if self.max_bytes <= 0:
            return
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size <= 0 or size + incoming <= self.max_bytes:
            return
        if self.backup_count <= 0:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        oldest = self.path.with_name(f"{self.path.name}.{self.backup_count}")
        try:
            oldest.unlink(missing_ok=True)
        except OSError:
            pass
        for index in range(self.backup_count - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            target = self.path.with_name(f"{self.path.name}.{index + 1}")
            if source.exists():
                try:
                    os.replace(source, target)
                except OSError:
                    pass
        try:
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))
        except OSError:
            pass

    def _append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        data = line.encode("utf-8")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self._lock_path()
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                self._rotate_locked(len(data))
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    try:
                        os.chmod(self.path, 0o600)
                    except OSError:
                        pass
                    view = memoryview(data)
                    while view:
                        written = os.write(fd, view)
                        if written <= 0:
                            raise OSError("could not write the agent log")
                        view = view[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)

    # ------------------------------------------------------------------ write
    def report(self, message: Any, *, level: str = "error",
               origin: str = "", tool: str = "", plugin: str = "",
               code: str = "", details: Any = None,
               link_uid: str = "") -> dict[str, Any]:
        """Append one failure/error report and return the stored record."""
        clean_level = _normalise_level(level)
        clean_message = _clean_message(message)
        clean_tool = _clean_text(tool, _MAX_NAME)
        clean_plugin = _clean_text(plugin, _MAX_NAME)
        clean_origin = str(origin or "").strip().lower()
        if not clean_origin:
            clean_origin = ("plugin" if clean_plugin
                            else "tool" if clean_tool else "agent")
        if clean_origin not in ORIGINS:
            raise ValueError(f"origin must be one of: {', '.join(ORIGINS)}")
        timestamp, stamp = _timestamp()
        record: dict[str, Any] = {
            "id": uuid.uuid4().hex[:16],
            "timestamp": timestamp,
            "time": stamp,
            "level": clean_level,
            "origin": clean_origin,
            "tool": clean_tool,
            "plugin": clean_plugin,
            "code": _clean_text(code, _MAX_CODE),
            "message": clean_message,
            "details": _clean_value(details) if details is not None else None,
            "link_uid": _clean_text(link_uid, _MAX_UID),
        }
        self._append(record)
        return record

    def report_tool_failure(self, tool: str, message: Any, **kwargs: Any
                            ) -> dict[str, Any]:
        """Report a failure that came from an agent tool."""
        kwargs.pop("tool", None)
        kwargs.pop("origin", None)
        return self.report(message, origin="tool",
                           tool=_clean_text(tool, _MAX_NAME), **kwargs)

    def report_plugin_failure(self, plugin: str, message: Any, **kwargs: Any
                              ) -> dict[str, Any]:
        """Report a failure that came from an app plugin (for example a hoster)."""
        kwargs.pop("plugin", None)
        kwargs.pop("origin", None)
        return self.report(message, origin="plugin",
                           plugin=_clean_text(plugin, _MAX_NAME), **kwargs)

    # ------------------------------------------------------------------ read
    def query(self, *, level: str | None = None, tool: str | None = None,
              plugin: str | None = None, code: str | None = None,
              since: float | None = None, limit: int = 100
              ) -> list[dict[str, Any]]:
        """Return matching records in time order, limited to the newest *limit*."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        limit = min(limit, 1000)
        clean_level = _normalise_level(level) if level is not None else None
        if since is not None:
            if isinstance(since, bool) or not isinstance(since, (int, float)) \
                    or not math.isfinite(since):
                raise ValueError("since must be a number (Unix timestamp)")
            since = float(since)
        matches: list[dict[str, Any]] = []
        for path in reversed(self._files_newest_first()):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(record, dict):
                            continue
                        if clean_level is not None \
                                and str(record.get("level") or "").lower() != clean_level:
                            continue
                        if tool is not None and record.get("tool") != tool:
                            continue
                        if plugin is not None and record.get("plugin") != plugin:
                            continue
                        if code is not None and record.get("code") != code:
                            continue
                        if since is not None:
                            try:
                                stamp = float(record.get("timestamp"))
                            except (TypeError, ValueError):
                                continue
                            if stamp < since:
                                continue
                        matches.append(record)
            except OSError:
                continue
        return matches[-limit:]

    def clear(self) -> int:
        """Remove the current log and its rotated backups. Return files removed."""
        with self._lock:
            lock_fd = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                lock_fd = os.open(self._lock_path(),
                                  os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                removed = 0
                for path in self._files_newest_first():
                    try:
                        path.unlink()
                        removed += 1
                    except FileNotFoundError:
                        pass
                return removed
            finally:
                if lock_fd is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    finally:
                        os.close(lock_fd)


_default_lock = threading.Lock()
_default_log: AgentLog | None = None


def default_agent_log() -> AgentLog:
    """The application-wide agent log at the standard XDG cache path."""
    global _default_log
    with _default_lock:
        if _default_log is None:
            _default_log = AgentLog()
        return _default_log


def report_failure(message: Any, *, level: str = "error", tool: str = "",
                   plugin: str = "", code: str = "", details: Any = None,
                   link_uid: str = "") -> dict[str, Any]:
    """Report a failure using the application-wide agent log."""
    origin = "plugin" if plugin else ("tool" if tool else "agent")
    return default_agent_log().report(
        message, level=level, origin=origin, tool=tool, plugin=plugin,
        code=code, details=details, link_uid=link_uid,
    )


def report_tool_failure(tool: str, message: Any, **kwargs: Any
                        ) -> dict[str, Any]:
    """Report a tool failure using the application-wide agent log."""
    kwargs.pop("tool", None)
    kwargs.pop("origin", None)
    return default_agent_log().report_tool_failure(tool, message, **kwargs)


def report_plugin_failure(plugin: str, message: Any, **kwargs: Any
                          ) -> dict[str, Any]:
    """Report a plugin failure using the application-wide agent log."""
    kwargs.pop("plugin", None)
    kwargs.pop("origin", None)
    return default_agent_log().report_plugin_failure(plugin, message, **kwargs)


__all__ = [
    "AgentLog",
    "LEVELS",
    "LOG_FILE",
    "ORIGINS",
    "default_agent_log",
    "report_failure",
    "report_plugin_failure",
    "report_tool_failure",
]
