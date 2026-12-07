"""Time based scheduler, mirroring JDownloader's scheduler feature."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from .config import SCHEDULE_FILE, config_dir
from .models import new_uid
from .store import read_json, write_json

ACTIONS = {
    "start": "Start downloads",
    "stop": "Stop downloads",
    "pause": "Pause downloads",
    "speedlimit_on": "Enable speed limit",
    "speedlimit_off": "Disable speed limit",
    "clipboard_on": "Clipboard monitor on",
    "clipboard_off": "Clipboard monitor off",
    "quit": "Quit JDLite",
}

DAYS = {
    "daily": "Every day",
    "weekdays": "Mon-Fri",
    "weekends": "Sat-Sun",
}

_WEEKDAYS = range(0, 5)  # Monday = 0


@dataclass
class Task:
    action: str = "start"
    time: str = "03:00"
    days: str = "daily"
    enabled: bool = True
    uid: str = field(default_factory=new_uid)
    last_run: str = ""

    def matches_day(self, weekday: int) -> bool:
        if self.days == "weekdays":
            return weekday in _WEEKDAYS
        if self.days == "weekends":
            return weekday in (5, 6)
        return True

    def should_fire(self, now: time.struct_time | None = None) -> bool:
        if not self.enabled:
            return False
        now = now or time.localtime()
        if not self.matches_day(now.tm_wday):
            return False
        if f"{now.tm_hour:02d}:{now.tm_min:02d}" != self.time:
            return False
        stamp = f"{now.tm_year}-{now.tm_mon:02d}-{now.tm_mday:02d} {self.time}"
        return self.last_run != stamp

    def mark_fired(self, now: time.struct_time | None = None) -> None:
        now = now or time.localtime()
        self.last_run = f"{now.tm_year}-{now.tm_mon:02d}-{now.tm_mday:02d} {self.time}"

    def to_dict(self) -> dict[str, Any]:
        return {"uid": self.uid, "action": self.action, "time": self.time,
                "days": self.days, "enabled": self.enabled, "last_run": self.last_run}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        return cls(
            action=str(data.get("action") or "start"),
            time=str(data.get("time") or "03:00"),
            days=str(data.get("days") or "daily"),
            enabled=bool(data.get("enabled", True)),
            uid=str(data.get("uid") or new_uid()),
            last_run=str(data.get("last_run") or ""),
        )


class ScheduleStore:
    def __init__(self, path=None) -> None:
        self.path = path or (config_dir() / SCHEDULE_FILE)
        self.tasks: list[Task] = []
        self.load()

    def load(self) -> None:
        data = read_json(self.path, [])
        tasks: list[Task] = []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                task = Task.from_dict(item)
                if task.action not in ACTIONS:
                    task.action = "start"
                if task.days not in DAYS:
                    task.days = "daily"
                tasks.append(task)
        self.tasks = tasks

    def save(self) -> None:
        write_json(self.path, [task.to_dict() for task in self.tasks])


class Scheduler(QObject):
    triggered = pyqtSignal(str)  # action name

    def __init__(self, store: ScheduleStore, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.store = store
        self._timer = QTimer(self)
        self._timer.setInterval(20000)
        self._timer.timeout.connect(self.tick)
        self._timer.start()

    def tick(self, now: time.struct_time | None = None) -> None:
        for task in self.store.tasks:
            if task.should_fire(now):
                task.mark_fired(now)
                self.store.save()
                self.triggered.emit(task.action)

    def set_tasks(self, tasks: list[Task]) -> None:
        self.store.tasks = tasks
        self.store.save()


def run_script(script: str, timeout: int = 60) -> tuple[bool, str]:
    """Run a user supplied reconnect script (JDownloader's reconnect hook)."""
    import subprocess

    if not script.strip():
        return False, "no reconnect script configured"
    try:
        completed = subprocess.run(script, shell=True, capture_output=True, text=True,
                                   timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    output = (completed.stdout or completed.stderr or "").strip().splitlines()
    return completed.returncode == 0, (output[-1] if output else "")


__all__ = ["ACTIONS", "DAYS", "Scheduler", "ScheduleStore", "Task", "run_script"]
