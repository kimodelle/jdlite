"""Permanent LinkGrabber filters, separate from named display views."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any, Iterable


@lru_cache(maxsize=256)
def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


@dataclass
class GrabFilter:
    enabled: bool = True
    name: str = ""
    pattern: str = ""
    regex: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GrabFilter":
        return cls(
            enabled=bool(data.get("enabled", True)),
            name=str(data.get("name") or ""),
            pattern=str(data.get("pattern") or ""),
            regex=bool(data.get("regex", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def matches(self, fields: Iterable[str]) -> bool:
        """True when the pattern matches any field (case-insensitive)."""
        pattern = self.pattern.strip()
        if not self.enabled or not pattern:
            return False
        values = [str(field) for field in fields if field]
        if self.regex:
            try:
                expression = _compile(pattern)
            except re.error:
                return False
            return any(expression.search(value) is not None for value in values)
        lowered = pattern.lower()
        return any(lowered in value.lower() for value in values)


__all__ = ["GrabFilter"]
