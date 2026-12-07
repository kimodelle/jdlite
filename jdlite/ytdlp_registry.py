"""yt-dlp's full extractor inventory, used to recognise media-page URLs.

yt-dlp ships about 1,750 site extractors. Its downloader already uses all of
them, but a download manager must first know that a URL belongs to one before
it can pick the yt-dlp engine. This module loads yt-dlp's extractor classes
once, lazily, and asks each extractor's own ``suitable()`` method whether it
owns a URL — the same check yt-dlp performs internally.

The Python package is preferred because it offers exact URL matching. When
yt-dlp is only available as a standalone binary (the PyInstaller release, for
example), :func:`extractor_inventory` falls back to ``--list-extractors`` for
the inventory and :func:`extractor_for` returns ``None``; the analyzer then
keeps its curated fast path and its opt-in page probe.
"""
from __future__ import annotations

import logging
import subprocess
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Iterable

log = logging.getLogger(__name__)

#: Matches are cached by URL: a page with hundreds of links should pay for the
#: extractor scan once per link, not once per grab.
CACHE_SIZE = 2048
MAX_URL_LENGTH = 4096
CLI_TIMEOUT = 30


@dataclass(frozen=True)
class ExtractorInventory:
    """What the installed yt-dlp offers for URL recognition."""

    version: str = ""
    total: int = 0
    site: int = 0
    source: str = ""  # "python", "cli" or ""
    detail: str = ""

    @property
    def label(self) -> str:
        if not self.site:
            return ""
        version = f"yt-dlp {self.version}" if self.version else "yt-dlp"
        return f"{self.site:,} site extractors ({version})"


def _load_yt_dlp() -> tuple[Iterable, str]:
    """Import yt-dlp and build its extractor classes (may take ~1 second)."""
    import yt_dlp
    from yt_dlp.extractor import gen_extractors

    return list(gen_extractors()), str(
        getattr(getattr(yt_dlp, "version", None), "__version__", "") or "")


def _key(extractor) -> str:
    try:
        return str(extractor.ie_key())
    except Exception:  # a broken third-party extractor must not break a grab
        return ""


def _cli_inventory(executable: str) -> ExtractorInventory:
    """Count extractors through ``yt-dlp --list-extractors``."""
    if not executable:
        return ExtractorInventory(detail="yt-dlp is not installed")
    try:
        completed = subprocess.run(
            [executable, "--list-extractors"], capture_output=True, text=True,
            timeout=CLI_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return ExtractorInventory(detail=f"could not run yt-dlp: {exc}")
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout or "").strip().splitlines()
        detail = message[-1] if message else f"exit code {completed.returncode}"
        return ExtractorInventory(detail=detail)
    names = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    site = sum(1 for name in names if name.lower() != "generic")
    version = ""
    try:
        version_run = subprocess.run(
            [executable, "--version"], capture_output=True, text=True,
            timeout=10, check=False,
        )
        first = (version_run.stdout or version_run.stderr or "").strip().splitlines()
        version = first[0].strip() if first else ""
    except (OSError, subprocess.SubprocessError):
        pass
    return ExtractorInventory(version=version, total=len(names), site=site,
                              source="cli")


class ExtractorRegistry:
    """Lazy, thread-safe view of yt-dlp's extractor set."""

    def __init__(
        self,
        module_loader: Callable[[], tuple[Iterable, str]] | None = None,
    ) -> None:
        self._module_loader = module_loader or _load_yt_dlp
        self._init_lock = threading.Lock()
        self._loaded = False
        self._extractors: list = []
        self._inventory = ExtractorInventory()
        self._cache: "OrderedDict[str, str | None]" = OrderedDict()
        self._cache_lock = threading.Lock()
        self._cli_lock = threading.Lock()
        self._cli_inventory: ExtractorInventory | None = None
        self._cli_executable = ""

    # ------------------------------------------------------------------ inventory
    def inventory(self, executable: str = "") -> ExtractorInventory:
        """Return the Python-backed inventory, or a CLI listing as fallback."""
        self._ensure_loaded()
        if self._inventory.source:
            return self._inventory
        if not executable:
            return self._inventory
        with self._cli_lock:
            if self._cli_inventory is None or self._cli_executable != executable:
                self._cli_inventory = _cli_inventory(executable)
                self._cli_executable = executable
            return self._cli_inventory

    # ------------------------------------------------------------------ matching
    def match(self, url: str) -> str | None:
        """Return the yt-dlp extractor key that owns *url*, if any."""
        if not isinstance(url, str) or len(url) > MAX_URL_LENGTH:
            return None
        if not url.lower().startswith(("http://", "https://")):
            return None
        with self._cache_lock:
            if url in self._cache:
                self._cache.move_to_end(url)
                return self._cache[url]
        self._ensure_loaded()
        hit: str | None = None
        for extractor in self._extractors:
            try:
                if extractor.suitable(url):
                    hit = _key(extractor) or None
                    break
            except Exception:  # one malformed extractor pattern is not fatal
                continue
        with self._cache_lock:
            self._cache[url] = hit
            self._cache.move_to_end(url)
            while len(self._cache) > CACHE_SIZE:
                self._cache.popitem(last=False)
        return hit

    # ------------------------------------------------------------------ internals
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._init_lock:
            if self._loaded:
                return
            try:
                extractors, version = self._module_loader()
                total = 0
                site: list = []
                for extractor in extractors:
                    total += 1
                    if _key(extractor) != "Generic":
                        site.append(extractor)
                self._extractors = site
                self._inventory = ExtractorInventory(
                    version=version, total=total, site=len(site), source="python")
                log.info("loaded %d yt-dlp site extractors (version %s)",
                         len(site), version or "unknown")
            except Exception as exc:
                # A missing Python package is normal for a standalone binary.
                log.info("yt-dlp Python extractors unavailable: %s", exc)
                self._inventory = ExtractorInventory(
                    detail=str(exc) or exc.__class__.__name__)
            finally:
                self._loaded = True


_REGISTRY = ExtractorRegistry()


def extractor_for(url: str) -> str | None:
    """Extractor key for *url*, or ``None`` when no site extractor owns it."""
    return _REGISTRY.match(url)


def extractor_inventory(executable: str = "") -> ExtractorInventory:
    return _REGISTRY.inventory(executable)


__all__ = ["ExtractorInventory", "ExtractorRegistry", "extractor_for",
           "extractor_inventory"]
