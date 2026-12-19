"""LinkCrawler rules: ordered URL rewrites, headers and site scripts.

JDownloader's LinkCrawler rules are a wide system.  JDLite implements the
local, useful core: for each URL the first enabled rule whose regular
expression matches may rewrite the URL, add request headers and/or select a
built-in site script.  A rule with an empty replacement keeps the URL, which
makes header-only and script-only rules possible.  The same headers travel
to page checks, yt-dlp metadata and the download job; a selected site script
runs its built-in hoster flow for the matching URL.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from .site_scripts import SITE_SCRIPTS, builtin_script

log = logging.getLogger(__name__)

MAX_RULES = 100
MAX_HEADERS = 32
MAX_NAME = 120
MAX_SCRIPT = 40
MAX_PATTERN = 2000
MAX_REPLACE = 2000
MAX_HEADER_VALUE = 4096
RULES_FILE_FORMAT = "jdlite-linkcrawler-rules"
RULES_FILE_VERSION = 1
MAX_RULE_FILE_BYTES = 1_000_000

_ABSOLUTE_REPLACEMENT_RE = re.compile(r"^https?://", re.IGNORECASE)
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
#: Header values must stay on one line; a newline would split the request.
_UNSAFE_HEADER_RE = re.compile(r"[\x00-\x1f\x7f]")


class RuleFileError(ValueError):
    """The selected file is not a readable LinkCrawler rule pack."""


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
    #: Key of a built-in site script, or empty for a plain rewrite/header rule.
    script: str = ""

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
            name=str(data.get("name") or "Rule")[:MAX_NAME],
            pattern=str(data.get("pattern") or "")[:MAX_PATTERN],
            replace=str(data.get("replace") or "")[:MAX_REPLACE],
            headers=headers,
            script=str(data.get("script") or "").strip().lower()[:MAX_SCRIPT],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "name": self.name,
            "pattern": self.pattern,
            "replace": self.replace,
            "headers": dict(self.headers),
            "script": self.script,
        }

    def headers_text(self) -> str:
        return "\n".join(f"{name}: {value}" for name, value in self.headers.items())

    def error(self) -> str:
        """Why this rule cannot run, or an empty string."""
        if len(self.name) > MAX_NAME:
            return (f"The website or rule name is too long "
                    f"(maximum {MAX_NAME} characters).")
        if not self.pattern.strip():
            return "A URL pattern is required."
        if len(self.pattern) > MAX_PATTERN:
            return (f"The URL pattern is too long "
                    f"(maximum {MAX_PATTERN} characters).")
        try:
            compiled = re.compile(self.pattern)
        except re.error as exc:
            return f"The URL pattern is not valid: {exc}"
        if self.replace:
            if len(self.replace) > MAX_REPLACE:
                return (f"The replacement is too long "
                        f"(maximum {MAX_REPLACE} characters).")
            try:
                # Parses capture-group references even when the sample does not
                # match, so a malformed replacement is rejected before saving.
                compiled.sub(self.replace, "", count=1)
            except (re.error, IndexError) as exc:
                return f"The replacement is not valid: {exc}"
        error = header_error(self.headers)
        if error:
            return error
        if self.script and builtin_script(self.script) is None:
            return f"Unknown built-in script: “{self.script}”."
        if not self.replace and not self.headers and not self.script:
            return "Add a replacement URL, a request header or a built-in script."
        return ""


@dataclass
class RuleImport:
    """Valid rules from an import file and a report of skipped entries."""

    rules: list[CrawlerRule] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    #: Entries past MAX_RULES in the file that were not examined.
    over_limit: int = 0


@dataclass
class RuleHit:
    """The first applicable rule, or the untouched URL."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)
    rule: str = ""
    script: str = ""


class CrawlerRules:
    """Compiled rules, applied in order; the first match wins."""

    def __init__(self, rules: Iterable[Any] | None = None) -> None:
        self.rules: list[CrawlerRule] = []
        self._compiled: list[tuple[CrawlerRule, re.Pattern[str]]] = []
        for raw in list(rules or [])[:MAX_RULES]:
            rule = raw if isinstance(raw, CrawlerRule) else CrawlerRule.from_dict(raw)
            if rule is None or not rule.enabled:
                continue
            if not rule.replace and not rule.headers and not rule.script:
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
            return RuleHit(url=final, headers=dict(rule.headers),
                           rule=rule.name, script=rule.script)
        return RuleHit(url=url)


def builtin_script_rule(key: str) -> CrawlerRule | None:
    """Build a ready-to-use rule for the named built-in site script."""
    script = builtin_script(key)
    if script is None:
        return None
    return CrawlerRule(enabled=True, name=script.label,
                       pattern=script.pattern, script=script.key)


def export_rules_json(rules: Iterable[CrawlerRule]) -> str:
    """Serialize *rules* as a portable JSON rule pack."""
    payload = {
        "format": RULES_FILE_FORMAT,
        "version": RULES_FILE_VERSION,
        "rules": [rule.to_dict() for rule in rules],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def import_rules_json(text: str) -> RuleImport:
    """Read an exported rule pack or a plain JSON list of rules.

    Invalid entries are skipped and reported in ``RuleImport.problems``.
    Raises RuleFileError when the file is not a rule pack.
    """
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise RuleFileError(f"The file is not valid JSON: {exc}") from exc
    if isinstance(data, list):
        raw_rules = data
    elif isinstance(data, dict):
        marker = data.get("format")
        if marker is not None and marker != RULES_FILE_FORMAT:
            raise RuleFileError("The file is not a JDLite LinkCrawler rules export.")
        version = data.get("version", RULES_FILE_VERSION)
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise RuleFileError("The rules file has an invalid format version.")
        if version > RULES_FILE_VERSION:
            raise RuleFileError("The rules file was created by a newer JDLite version.")
        raw_rules = data.get("rules")
        if not isinstance(raw_rules, list):
            raise RuleFileError("The rules file needs a list named “rules”")
    else:
        raise RuleFileError(
            "The rules file needs a list of rules or an object with a “rules” list.")

    result = RuleImport()
    for position, raw in enumerate(raw_rules):
        if position >= MAX_RULES:
            result.over_limit = len(raw_rules) - MAX_RULES
            break
        if not isinstance(raw, dict):
            result.problems.append(f"Entry {position + 1} is not a rule object.")
            continue
        length_problem = _field_length_error(raw)
        if length_problem:
            result.problems.append(f"Entry {position + 1}: {length_problem}")
            continue
        raw_headers = raw.get("headers")
        if raw_headers is not None:
            if isinstance(raw_headers, str):
                headers, header_problem = parse_headers(raw_headers)
            elif isinstance(raw_headers, dict):
                headers = {str(name).strip(): str(value).strip()
                           for name, value in raw_headers.items()}
                header_problem = header_error(headers)
            else:
                headers, header_problem = {}, "Headers must be an object or header text."
            if header_problem:
                result.problems.append(f"Entry {position + 1}: {header_problem}")
                continue
            raw = {**raw, "headers": headers}
        rule = CrawlerRule.from_dict(raw)
        if rule is None:
            result.problems.append(f"Entry {position + 1} is not a rule object.")
            continue
        error = rule.error()
        if error:
            result.problems.append(f"Entry {position + 1} ({rule.name}): {error}")
            continue
        result.rules.append(rule)
    return result


def _field_length_error(raw: dict[str, Any]) -> str:
    for key, limit, label in (
            ("name", MAX_NAME, "The website or rule name"),
            ("script", MAX_SCRIPT, "The built-in script name"),
            ("pattern", MAX_PATTERN, "The URL pattern"),
            ("replace", MAX_REPLACE, "The replacement")):
        value = raw.get(key)
        if value is not None and len(str(value)) > limit:
            return f"{label} is too long (maximum {limit} characters)."
    return ""


def read_rules_file(path: Path) -> RuleImport:
    """Read a UTF-8 rule pack no larger than MAX_RULE_FILE_BYTES."""
    file_path = Path(path)
    if file_path.stat().st_size > MAX_RULE_FILE_BYTES:
        raise RuleFileError("The rules file is larger than 1 MB.")
    return import_rules_json(file_path.read_text(encoding="utf-8-sig"))


def write_rules_file(path: Path, rules: Iterable[CrawlerRule]) -> None:
    """Write a rule pack atomically with owner-only permissions.

    Header values can contain credentials, so the new file is always mode
    0600. A failed write leaves an existing export untouched.
    """
    file_path = Path(path)
    text = export_rules_json(rules)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{file_path.name}.", suffix=".tmp", dir=file_path.parent)
    try:
        try:
            os.fchmod(fd, 0o600)
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, file_path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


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
    "RuleFileError",
    "RuleHit",
    "RuleImport",
    "MAX_NAME",
    "MAX_PATTERN",
    "MAX_REPLACE",
    "MAX_RULE_FILE_BYTES",
    "RULES_FILE_FORMAT",
    "RULES_FILE_VERSION",
    "SITE_SCRIPTS",
    "builtin_script_rule",
    "export_rules_json",
    "header_error",
    "import_rules_json",
    "parse_headers",
    "read_rules_file",
    "write_rules_file",
]
