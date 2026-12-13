"""Automatic LinkGrabber move policy.

This module owns the two conditions that decide whether a freshly grabbed
link may be moved to Downloads automatically:

* the user's optional file-extension allowlist, and
* the permanent LinkGrabber filters (links hidden by them are never auto-moved).

It deliberately does not know about views, visibility or the Show filtered
toggle.  Those are display concerns; an automatic move must not be widened by
turning on an inspection toggle.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Protocol
from urllib.parse import parse_qs, unquote, urlsplit

_SPLIT = re.compile(r"[,;\s]+")
_EXTENSION = re.compile(r"[a-z0-9][a-z0-9+_-]*")
# Suffixes commonly found on release/title names rather than in a real file.
# Ambiguous tokens that are also real extensions (aac, ac3, dts, av1, hevc,
# h264, h265, dv) are deliberately absent: the planned file name must win, or
# an allowlist could move a file type the user excluded.
_TITLE_EXTENSION = re.compile(
    r"(?:v\d+|\d{3,4}[pi]|\d{3,4}x\d{3,4}|\d+k|\d+|"
    r"web[- ]?dl|webrip|web|bluray|brrip|bdrip|dvdrip|hdtv|hdrip|remux|"
    r"x26[45]|hdr(?:10)?|dolbyvision|atmos|"
    r"10bit|proper|repack|extended|uncut|multi|dual)", re.I)
_PAGE_EXTENSIONS = frozenset({
    "asp", "aspx", "cgi", "htm", "html", "jsp", "php", "shtml",
})


class LinkLike(Protocol):
    uid: str
    name: str
    url: str


class PackageLike(Protocol):
    links: Iterable[LinkLike]


def _normalize_token(raw: str) -> str:
    token = raw.strip().lower()
    # Accept the wildcard spellings people commonly use in extension fields:
    # ``*.mp4``, ``*mp4`` and ``mp4*``.
    if token.startswith("*"):
        token = token[1:]
    if token.endswith("*"):
        token = token[:-1]
    return token.lstrip(".")


def parse_extensions(value: Any) -> tuple[list[str], list[str]]:
    """Return ``(valid, invalid)`` normalized extension tokens.

    A value may be a comma/semicolon/space separated string or a list.  Empty
    and whitespace-only input is valid and means "all extensions".  Invalid
    tokens are reported so a UI can refuse to save a nonempty, unparsable
    value instead of silently turning it into the unrestricted default.
    """
    if value is None:
        return [], []
    if isinstance(value, str):
        raw_items: list[Any] = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_items = list(value)
    else:
        # A nonempty malformed persistence value must fail closed, not look
        # like the unrestricted empty setting.
        return [], [str(value)[:60] or "?"]
    valid: list[str] = []
    invalid: list[str] = []
    seen_valid: set[str] = set()
    seen_invalid: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            # A nonempty list with a non-string member is malformed, not the
            # unrestricted empty setting.
            shown = str(item)[:60] or "?"
            if shown not in seen_invalid:
                seen_invalid.add(shown)
                invalid.append(shown)
            continue
        for raw in _SPLIT.split(item):
            token = _normalize_token(raw)
            if not token:
                if raw.strip() and raw.strip() not in seen_invalid:
                    seen_invalid.add(raw.strip())
                    invalid.append(raw.strip())
                continue
            if not _EXTENSION.fullmatch(token):
                if raw.strip() not in seen_invalid:
                    seen_invalid.add(raw.strip())
                    invalid.append(raw.strip())
                continue
            if token in seen_valid:
                continue
            seen_valid.add(token)
            valid.append(token)
    return valid, invalid


def _suffix(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    # A display name normally has no query, but accept one defensively.
    text = text.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    suffix = Path(text).suffix
    return suffix[1:].lower() if suffix and len(suffix) > 1 else ""


def _url_suffix(url: str) -> str:
    try:
        parts = urlsplit(str(url or ""))
    except (TypeError, ValueError):
        return _suffix(str(url or ""))
    path_suffix = _suffix(unquote(parts.path))
    if path_suffix:
        return path_suffix
    # Some download endpoints carry the filename only in a query parameter,
    # e.g. ``/get?file=movie.mp4``.  Only the usual parameter names are used:
    # scanning every value could mistake a token for a file extension.
    try:
        query = parse_qs(parts.query)
    except ValueError:
        return ""
    for key in ("file", "filename", "name", "download", "url"):
        for value in query.get(key, ()):
            suffix = _suffix(unquote(value))
            if suffix:
                return suffix
    return ""


def link_extension(link: LinkLike) -> str:
    """Return the most credible final extension for *link*, or ``""``.

    The planned filename normally wins: yt-dlp names carry the real media
    suffix even when the page URL does not.  A dotted title such as
    ``My Video 2024.1080p`` has a title-like suffix, not a file extension, so
    the URL path is used for that case.  Query strings and fragments are
    stripped, and percent-encoded URL paths are decoded.
    """
    name_extension = _suffix(link.name)
    url_extension = _url_suffix(link.url)
    if (name_extension and _TITLE_EXTENSION.fullmatch(name_extension)
            and url_extension and url_extension not in _PAGE_EXTENSIONS):
        return url_extension
    return name_extension or url_extension


@dataclass(frozen=True)
class AutoMovePolicy:
    """The one owner of automatic-move eligibility.

    An empty extension set means "all extensions" and therefore preserves the
    historical behaviour: every newly added link is eligible except links
    hidden by permanent filters.  A stored invalid nonempty setting is
    different: it fails closed and moves nothing until corrected.
    """

    extensions: frozenset[str] = frozenset()
    invalid: bool = False

    def __post_init__(self) -> None:
        valid, invalid = parse_extensions(self.extensions)
        object.__setattr__(self, "extensions", frozenset(valid))
        object.__setattr__(self, "invalid", bool(self.invalid or invalid))

    @classmethod
    def from_setting(cls, value: Any, *, invalid: bool = False) -> "AutoMovePolicy":
        valid, bad = parse_extensions(value)
        return cls(frozenset(valid), invalid=bool(invalid or bad))

    def allows(self, link: LinkLike) -> bool:
        if self.invalid:
            return False
        if not self.extensions:
            return True
        return link_extension(link) in self.extensions

    def eligible(self, added_uids: Iterable[str], packages: Iterable[PackageLike],
                 excluded_uids: Iterable[str] = ()) -> set[str]:
        """Return the newly added UIDs allowed to move automatically.

        ``excluded_uids`` is the permanent-filter result supplied by the
        LinkGrabber panel.  It is applied even when an inspection toggle or a
        display view would reveal those rows: automatic moves stay strict.
        UIDs no longer present in a package are ignored.
        """
        if self.invalid:
            return set()
        wanted = set(added_uids) - set(excluded_uids)
        if not wanted:
            return set()
        return {
            link.uid
            for package in packages
            for link in package.links
            if link.uid in wanted and self.allows(link)
        }


__all__ = [
    "AutoMovePolicy",
    "LinkLike",
    "PackageLike",
    "link_extension",
    "parse_extensions",
]
