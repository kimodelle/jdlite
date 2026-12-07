"""Packagizer-style rules: match links, rename files, set package and path.

Rules are evaluated in order for every grabbed link.  A rule matches when all
of its non-empty patterns match.  The first matching rule that sets a package
name/folder/comment wins those package-level values; filename replacements run
in order for every matching rule.  ``stop`` ends rule processing for that link.
"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable
from urllib.parse import unquote, urlsplit

log = logging.getLogger(__name__)


@dataclass
class PackagizerRule:
    enabled: bool = True
    name: str = ""
    url_pattern: str = ""
    filename_pattern: str = ""
    rename: str = ""
    package_name: str = ""
    folder: str = ""
    comment: str = ""
    stop: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PackagizerRule":
        return cls(
            enabled=bool(data.get("enabled", True)),
            name=str(data.get("name") or ""),
            url_pattern=str(data.get("url_pattern") or ""),
            filename_pattern=str(data.get("filename_pattern") or ""),
            rename=str(data.get("rename") or ""),
            package_name=str(data.get("package_name") or ""),
            folder=str(data.get("folder") or ""),
            comment=str(data.get("comment") or ""),
            stop=bool(data.get("stop", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PreparedItem:
    name: str
    comment: str = ""


@dataclass
class PreparedPackage:
    name: str
    folder: str = ""
    comment: str = ""
    items: list[PreparedItem] = field(default_factory=list)


def _filename_for(url: str) -> str:
    path = unquote(urlsplit(url).path)
    return path.rsplit("/", 1)[-1] or "download"


def _pattern_matches(pattern: str, text: str) -> bool:
    if not pattern:
        return True
    try:
        return re.search(pattern, text) is not None
    except re.error:
        log.warning("ignoring invalid Packagizer regex: %s", pattern)
        return False


def _replace(pattern: str, replacement: str, text: str) -> str:
    try:
        updated = re.sub(pattern, replacement, text)
    except re.error:
        log.warning("ignoring invalid Packagizer rename regex: %s", pattern)
        return text
    return updated.strip() or text


def prepare_package(
    rules: Iterable[dict[str, Any] | PackagizerRule],
    package_name: str,
    folder: str,
    comment: str,
    items: list[dict[str, Any]],
) -> PreparedPackage:
    """Apply rules to one package's items without mutating the input."""
    parsed: list[PackagizerRule] = []
    for raw in rules:
        rule = raw if isinstance(raw, PackagizerRule) else PackagizerRule.from_dict(raw)
        if rule.enabled:
            parsed.append(rule)

    prepared_items: list[PreparedItem] = []
    package_comments = [comment] if comment else []
    package_name_set = False
    folder_set = False

    for item in items:
        url = str(item.get("url") or "")
        filename = str(item.get("name") or "") or _filename_for(url)
        item_comment = str(item.get("comment") or "")

        for rule in parsed:
            # A rule with no pattern is too broad to be useful and would make
            # new rules silently rewrite every link.  Require one pattern.
            if not rule.url_pattern and not rule.filename_pattern:
                continue
            if not _pattern_matches(rule.url_pattern, url):
                continue
            if not _pattern_matches(rule.filename_pattern, filename):
                continue

            if rule.filename_pattern and rule.rename:
                filename = _replace(rule.filename_pattern, rule.rename, filename)
            if rule.package_name and not package_name_set:
                package_name = rule.package_name
                package_name_set = True
            if rule.folder and not folder_set:
                folder = rule.folder
                folder_set = True
            if rule.comment and rule.comment not in package_comments:
                package_comments.append(rule.comment)
            if rule.stop:
                break

        prepared_items.append(PreparedItem(name=filename, comment=item_comment))

    return PreparedPackage(
        name=package_name,
        folder=folder,
        comment="  ".join(package_comments),
        items=prepared_items,
    )


__all__ = ["PackagizerRule", "PreparedItem", "PreparedPackage", "prepare_package"]
