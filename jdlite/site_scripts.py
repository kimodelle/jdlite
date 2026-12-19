"""Built-in LinkCrawler site scripts.

A site script is a named page-navigation setup that a LinkCrawler rule can
select.  It is not arbitrary JavaScript: the script runs the built-in hoster
flow for that site, while the rule supplies the URL pattern, optional rewrite
and optional headers.  This lets a user add or disable site handling from the
LinkCrawler rules dialog without writing code.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BuiltinScript:
    """One selectable LinkCrawler script."""

    key: str
    label: str
    description: str
    pattern: str
    hoster: str = ""


EXLOAD_PATTERN = (
    r"(?i)^https?://(?:[a-z0-9-]+\.)*ex-load\.com/(?:"
    r"d/[a-z0-9]+/?"
    r"|(?:d|e)/[a-z0-9]{12}/?"
    r"|embed-[a-z0-9]{12}\.html/?"
    r"|[a-z0-9]{12}(?:/[^/?#]+(?:\.html)?)?/?"
    r"|dl/?\?(?:[^#]*&)?id=[a-z0-9]{12}(?:[&#].*)?"
    r")(?:[?#].*)?$"
)

SITE_SCRIPTS: dict[str, BuiltinScript] = {
    "exload": BuiltinScript(
        key="exload",
        label="Ex-Load download script",
        description=(
            "Open ex-load file pages, detect file errors, premium-only files "
            "and the free-download countdown, and run the free flow with "
            "plaintext-captcha or widget-token hand-off."
        ),
        pattern=EXLOAD_PATTERN,
        hoster="exload",
    ),
}


def builtin_script(key: str) -> BuiltinScript | None:
    """Return the named built-in script, or ``None`` when unknown."""
    return SITE_SCRIPTS.get((key or "").strip().lower())


__all__ = ["BuiltinScript", "EXLOAD_PATTERN", "SITE_SCRIPTS", "builtin_script"]
