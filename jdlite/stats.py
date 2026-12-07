"""Session statistics and the speed history used by the graph widget."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class Totals:
    downloaded: int = 0
    files: int = 0
    failed: int = 0
    per_host: dict[str, int] = field(default_factory=dict)


class StatsTracker:
    """Collects a 5 minute speed history (one sample per second) and totals."""

    def __init__(self, history: int = 300) -> None:
        self.speeds: deque[float] = deque(maxlen=history)
        self.session = Totals()
        self._last_sample = 0.0
        self._peak = 0.0

    def record(self, speed: float, *, now: float | None = None) -> None:
        now = now if now is not None else time.monotonic()
        if now - self._last_sample < 0.9:
            return
        self._last_sample = now
        self.speeds.append(max(0.0, float(speed or 0.0)))
        if speed > self._peak:
            self._peak = float(speed)

    def add_file(self, host: str, size: int) -> None:
        self.session.files += 1
        self.session.downloaded += max(0, int(size or 0))
        host = host or "unknown"
        self.session.per_host[host] = self.session.per_host.get(host, 0) + max(0, int(size or 0))

    def add_failure(self) -> None:
        self.session.failed += 1

    @property
    def peak(self) -> float:
        return self._peak

    def series(self) -> list[float]:
        return list(self.speeds)

    def average(self) -> float:
        if not self.speeds:
            return 0.0
        return sum(self.speeds) / len(self.speeds)

    def reset(self) -> None:
        self.speeds.clear()
        self.session = Totals()
        self._peak = 0.0


__all__ = ["StatsTracker", "Totals"]
