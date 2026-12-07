"""LinkCrawler rules: ordered URL rewrites and custom request headers.

JDownloader's LinkCrawler rules are a wide system.  JDLite implements the
local, useful core: for each URL the first enabled rule whose regular
expression matches may rewrite the URL and/or add request headers.  A rule
with an empty replacement keeps the URL, which makes header-only rules
possible.  The same headers travel to page checks, yt-dlp metadata and the
download job.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

MAX_RULES = 100
MAX_HEADERS = 32
MAX_PATTERN = 2000
MAX_REPLACE = 2000
MAX_HEADER_VALUE = 4096

_ABSOLUTE_REPLACEMENT_RE = re.compile(r"^https?://", re.IGNORECASE)
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
#: Header values must stay on one line; a newline would split the request.
_UNSAFE_HEADER_RE = re.compile(r"[\x00-\x1f\x7f]")


def header_error(headers: dict[str, str]) -> str:
    """Return why *headers* cannot be sent, or an empty string."""
    if len(headers) > MAX_HEADERS:
        return f"Use at most {MAX_HEADERS} headers per rule."
    for name, value in headers.items():
        if not name or not _HEADER_NAME_RE.match(name):
            return f"“{name}” is not a valid header name."
        if len(value) > MAX_HEADER_VALUE:
            return f"The value of “{name}” is too long."
        if _UNSAFE_HEADER_RE.search(value):
            return f"The value of “{name}” must not contain newlines or control characters."
    return ""


def parse_headers(text: str) -> tuple[dict[str, str], str]:
    """Parse ``Name: value`` lines from the rule editor.

    Blank lines and lines starting with ``#`` are ignored.  Duplicate names
    keep the last value, matching normal HTTP header replacement.
    """
    headers: dict[str, str] = {}
    for number, line in enumerate((text or "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition(":")
        name = name.strip()
        if not separator or not name:
            return {}, f"Header line {number} needs the form “Name: value”."
        headers[name] = value.strip()
    error = header_error(headers)
    return ({} if error else headers), error


@dataclass
class CrawlerRule:
    """One ordered LinkCrawler rule."""

    enabled: bool = True
    name: str = "Rule"
    pattern: str = ""
    replace: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Any) -> "CrawlerRule | None":
        if not isinstance(data, dict):
            return None
        raw_headers = data.get("headers")
        if isinstance(raw_headers, str):
            headers, _error = parse_headers(raw_headers)
        elif isinstance(raw_headers, dict):
            headers = {}
            for name, value in list(raw_headers.items())[:MAX_HEADERS]:
                name = str(name).strip()
                value = str(value).strip()
                if (name and _HEADER_NAME_RE.match(name)
                        and not _UNSAFE_HEADER_RE.search(value)):
                    headers[name] = value
        else:
            headers = {}
        return cls(
            enabled=bool(data.get("enabled", True)),
            name=str(data.get("name") or "Rule")[:120],
            pattern=str(data.get("pattern") or "")[:MAX_PATTERN],
            replace=str(data.get("replace") or "")[:MAX_REPLACE],
            headers=headers,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "name": self.name,
            "pattern": self.pattern,
            "replace": self.replace,
            "headers": dict(self.headers),
        }

    def headers_text(self) -> str:
        return "\n".join(f"{name}: {value}" for name, value in self.headers.items())

    def error(self) -> str:
        """Why this rule cannot run, or an empty string."""
        if not self.pattern.strip():
            return "A URL pattern is required."
        try:
            compiled = re.compile(self.pattern)
        except re.error as exc:
            return f"The URL pattern is not valid: {exc}"
        if self.replace:
            try:
                # Parses capture-group references even when the sample does not
                # match, so a malformed replacement is rejected before saving.
                compiled.sub(self.replace, "", count=1)
            except re.error as exc:
                return f"The replacement is not valid: {exc}"
        error = header_error(self.headers)
        if error:
            return error
        if not self.replace and not self.headers:
            return "Add a replacement URL or at least one request header."
        return ""


@dataclass
class RuleHit:
    """The first applicable rule, or the untouched URL."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)
    rule: str = ""


class CrawlerRules:
    """Compiled rules, applied in order; the first match wins."""

    def __init__(self, rules: Iterable[Any] | None = None) -> None:
        self.rules: list[CrawlerRule] = []
        self._compiled: list[tuple[CrawlerRule, re.Pattern[str]]] = []
        for raw in list(rules or [])[:MAX_RULES]:
            rule = raw if isinstance(raw, CrawlerRule) else CrawlerRule.from_dict(raw)
            if rule is None or not rule.enabled:
                continue
            if not rule.replace and not rule.headers:
                continue
            error = rule.error()
            if error:
                log.warning("ignoring LinkCrawler rule %s: %s", rule.name, error)
                continue
            try:
                compiled = re.compile(rule.pattern)
            except re.error:
                continue
            self.rules.append(rule)
            self._compiled.append((rule, compiled))

    @classmethod
    def from_settings(cls, rules: Any) -> "CrawlerRules":
        return cls(rules if isinstance(rules, list) else [])

    def apply(self, url: str) -> RuleHit:
        """Return the rewritten URL and headers from the first matching rule."""
        if not _valid_http_url(url):
            return RuleHit(url=url)
        for rule, compiled in self._compiled:
            match = compiled.search(url)
            if match is None:
                continue
            final = url
            if rule.replace:
                if _ABSOLUTE_REPLACEMENT_RE.match(rule.replace):
                    # An absolute replacement is a complete URL, even when the
                    # pattern matched only a suffix. Expand its capture groups
                    # against that match instead of concatenating two URLs.
                    try:
                        final = match.expand(rule.replace)
                    except (re.error, IndexError) as exc:
                        log.warning("LinkCrawler rule %s has an invalid replacement: %s",
                                    rule.name, exc)
                        continue
                else:
                    try:
                        final = compiled.sub(rule.replace, url, count=1)
                    except (re.error, IndexError) as exc:
                        log.warning("LinkCrawler rule %s has an invalid replacement: %s",
                                    rule.name, exc)
                        continue
                if not _valid_http_url(final):
                    log.warning("LinkCrawler rule %s produced an invalid URL: %r",
                                rule.name, final)
                    continue
            return RuleHit(url=final, headers=dict(rule.headers), rule=rule.name)
        return RuleHit(url=url)


def _valid_http_url(url: str) -> bool:
    if not url or any(char.isspace() for char in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


__all__ = [
    "CrawlerRule",
    "CrawlerRules",
    "RuleHit",
    "header_error",
    "parse_headers",
]
