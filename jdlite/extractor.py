"""Link analysis: probing, host detection, page crawling, container files.

The analyzer runs in worker threads and reports its findings through a small
callback so the UI can fill the LinkGrabber as results arrive.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

from .accounts import AccountStore, auth_headers_for
from .agent_log import AgentLog
from .config import Settings
from .crawler_rules import CrawlerRules, RuleHit
from .engine_ytdlp import (
    describe_media,
    find_ytdlp,
    media_metadata,
    playlist_entries,
)
from .engines import JobError, JobOptions
from .hosters import Hoster, HosterInfo, hoster_for, hoster_named, inspect_link
from .net import (
    BLOCK,
    CONTAINER_EXTENSIONS,
    CookieStore,
    HttpError,
    MEDIA_EXTENSIONS,
    STREAM_EXTENSIONS,
    Probe,
    http_open,
    name_from_url,
    probe_url,
    sanitize_filename,
    url_extension,
)
from .site_scripts import builtin_script
from .plugins import (
    domain_of,
    engine_for,
    fallback_package_name,
    host_label,
    huggingface_package_name,
    is_huggingface_file_link,
    is_huggingface_host,
    is_huggingface_page_link,
    is_media_site,
    looks_like_playlist_url,
    playlist_hint,
)
from .ytdlp_registry import extractor_for

log = logging.getLogger(__name__)

#: The opt-in "ask yt-dlp about an unrecognized page" probe is deliberately
#: small: roots and crawler-yielded page links share a per-grab budget, one
#: process per URL, and a failed probe is cached briefly so a repeated grab
#: does not keep paying for a page yt-dlp cannot extract.
PROBE_LIMIT = 3
#: Extractor validation has its own budget so it cannot starve the opt-in
#: unrecognized-page probe, and vice versa.
EXTRACTOR_PROBE_LIMIT = 3
#: An extractor-matched page link with no confirmed media is fetched once so
#: its ordinary links can be discovered. Cap those page crawls per grab.
PAGE_MINE_LIMIT = 64
#: When a capped extractor check was skipped and mining found nothing, one
#: final metadata check may still prove the page itself is a player.
EXTRACTOR_OVERFLOW_LIMIT = PAGE_MINE_LIMIT
#: Pages beyond the HTTP-crawl cap still get one metadata-only chance, under a
#: separate bound so a huge listing cannot spawn unlimited yt-dlp processes.
EXTRACTOR_CAP_PROBE_LIMIT = 64
#: A page whose video lives in an iframe gets one extra crawl of that player
#: page. Bound both the per-page and per-grab number of iframe crawls.
EMBED_CRAWL_LIMIT = 8
EMBED_TOTAL_LIMIT = 32
PROBE_TIMEOUT = 20
PROBE_NEGATIVE_TTL = 60.0
PROBE_CACHE_SIZE = 64
#: Asset suffixes are never worth a metadata probe; without this list a page
#: full of CSS/JS could spend the whole per-grab budget before its media link.
PROBE_SKIP_EXTENSIONS = {
    ".css", ".js", ".mjs", ".cjs", ".map", ".json", ".xml", ".rss", ".atom",
    ".txt", ".csv", ".tsv", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".ico", ".webmanifest", ".manifest",
}
#: Page links with these path markers are probed before ordinary navigation.
PROBE_URL_HINTS = ("/v/", "/video", "/watch", "/player", "/embed", "/clip",
                   "/media", "/movie", "/episode")
_ProbeKey = tuple[Any, ...]
_PROBE_CACHE: "OrderedDict[_ProbeKey, tuple[float, dict[str, Any] | None]]" = OrderedDict()
#: Context (referer and cookie values) that produced a cached negative probe.
#: A failure without the page cookie must not hide a later retry with it.
_PROBE_CONTEXT: dict[_ProbeKey, tuple[str, tuple]] = {}
_PROBE_INFLIGHT: dict[_ProbeKey, threading.Event] = {}
_PROBE_LOCK = threading.Lock()

URL_RE = re.compile(r"https?://[^\s<>\"'`\\\}\)\]]+", re.IGNORECASE)
_SCRIPT_URL_RE = re.compile(r"https?://[^\"'\\\s<>]{6,300}", re.IGNORECASE)
#: Player configs are JavaScript/JSON, so a URL often appears escaped
#: (``https:\/\/cdn\/master.m3u8``). These helpers decode those strings before
#: resolving them against the page.
_JS_ESCAPE_RE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2}))")
_QUOTED_RE = re.compile(r"""["']((?:\\.|[^"'\\]){1,1000})["']""")
#: Keys used by player configs for the actual stream. Their values are worth
#: keeping even when the host serves an extensionless URL.
_MEDIA_KEY_RE = re.compile(
    r"""(?<![A-Za-z0-9_$])["']?(?:file|hls|hls_?url|dash|dash_?url|
         content_?url|video_?url|playback_?url|stream_?url)["']?\s*[:=]\s*["']
         ([^"']{1,1000})["']""",
    re.IGNORECASE | re.VERBOSE)
_TRAILING = ".,;:!?)]}\"'"
#: Extensionless values from generic `file` keys are only useful when they
#: point at a player/stream. These directories are almost always site assets.
_ASSET_PATH_HINTS = ("/assets/", "/static/", "/js/", "/css/", "/fonts/",
                     "/images/", "/img/")
#: Article/page suffixes are not media container suffixes: a yt-dlp page
#: link such as ``/news/clip.html`` must be saved as ``clip.mkv``, not as an
#: HTML file holding video bytes.
_DOCUMENT_SUFFIXES = {".html", ".htm", ".php", ".asp", ".aspx", ".jsp",
                      ".cgi", ".shtml", ".xhtml"}


# ---------------------------------------------------------------- helpers
def normalize_url(raw: str) -> str | None:
    value = (raw or "").strip().strip("\"'<>")
    value = value.rstrip(_TRAILING)
    if not value:
        return None
    if value.startswith(("magnet:", "ftp:")):
        return None
    if value.startswith("//"):
        value = "https:" + value
    if not value.lower().startswith(("http://", "https://")):
        if " " in value:
            return None
        # A bare word is not a link, but host:port and intranet paths are.
        if "." not in value and ":" not in value and "/" not in value:
            return None
        value = "https://" + value
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    # Dotless hosts (localhost, NAS names, container names) are valid.
    if not parts.hostname:
        return None
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc, path, parts.query, ""))


def extract_urls_from_text(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in URL_RE.finditer(text or ""):
        url = normalize_url(match.group(0))
        if url and url not in seen:
            seen.add(url)
            found.append(url)
    return found


def _media_name_from_url(url: str) -> str:
    """A filename for a yt-dlp link, without a page or manifest suffix."""
    name = name_from_url(url)
    stem, suffix = os.path.splitext(name)
    if stem and suffix.lower() in (_DOCUMENT_SUFFIXES | STREAM_EXTENSIONS):
        return stem
    return name


def _decode(data: bytes, content_type: str) -> str:
    charset = "utf-8"
    match = re.search(r"charset=([\w-]+)", content_type or "", re.IGNORECASE)
    if match:
        charset = match.group(1)
    try:
        return data.decode(charset, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


class PageParser(HTMLParser):
    """Collects the links a LinkGrabber cares about."""

    _ATTRS = ("href", "src", "data-src", "data-href", "data-url", "data-file",
              "data-original", "data-mp4", "data-video", "data-video-src",
              "data-source", "data-stream", "data-hls", "data-dash")
    _MEDIA_ATTRS = ("src", "data-src", "data-video-src", "data-source",
                    "data-stream", "data-file", "data-url", "data-hls",
                    "data-dash", "data-mp4")
    _OG = {"og:video", "og:video:url", "og:video:secure_url", "og:image",
           "og:audio", "og:audio:url", "twitter:player:stream"}

    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.title = ""
        self.links: list[str] = []
        #: Sources taken from a real video/audio element are media even when
        #: their URL has no file suffix (common for HLS/DASH endpoints).
        self.media: list[str] = []
        self.embeds: list[str] = []
        self.scripts: list[str] = []
        self._in_title = False
        self._in_script = False

    @staticmethod
    def _usable(raw: str | None) -> str:
        if not raw:
            return ""
        raw = raw.strip()
        if not raw or raw.startswith(("javascript:", "data:", "blob:",
                                      "mailto:", "#")):
            return ""
        return raw

    def _add(self, raw: str | None) -> None:
        raw = self._usable(raw)
        if not raw:
            return
        try:
            self.links.append(urljoin(self.base, raw))
        except ValueError:
            pass

    def _add_media(self, raw: str | None) -> None:
        raw = self._usable(raw)
        if not raw:
            return
        try:
            self.media.append(urljoin(self.base, raw))
        except ValueError:
            pass

    def _add_embed(self, raw: str | None) -> None:
        raw = self._usable(raw)
        if not raw:
            return
        try:
            self.embeds.append(urljoin(self.base, raw))
        except ValueError:
            pass

    def handle_starttag(self, tag: str, attrs) -> None:
        values = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag == "script":
            self._in_script = True
        if tag == "base" and values.get("href"):
            try:
                self.base = urljoin(self.base, values["href"])
            except ValueError:
                pass
        for attr in self._ATTRS:
            if attr in values:
                self._add(values[attr])
        if tag in ("video", "source", "audio"):
            for attr in self._MEDIA_ATTRS:
                if attr in values:
                    self._add_media(values[attr])
        if tag in ("iframe", "embed"):
            for attr in ("src", "data-src"):
                if attr in values:
                    self._add_embed(values[attr])
        elif tag == "object":
            self._add_embed(values.get("data"))
        if tag == "meta":
            prop = (values.get("property") or values.get("name") or "").lower()
            if prop in self._OG:
                self._add(values.get("content"))
                if prop.startswith("og:video"):
                    self._add_embed(values.get("content"))

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.scripts.append(data)
        if self._in_title:
            self.title += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag == "script":
            self._in_script = False


def _js_text(value: str) -> str:
    """Decode the escapes used for URLs inside a player config."""
    def replace(match: re.Match) -> str:
        code = match.group(1) or match.group(2)
        try:
            return chr(int(code, 16))
        except ValueError:
            return match.group(0)

    value = _JS_ESCAPE_RE.sub(replace, value)
    while "\\/" in value:
        value = value.replace("\\/", "/")
    return unescape(value)


def _script_media_urls(text: str, base: str) -> tuple[list[str], list[str]]:
    """Find absolute, escaped and relative media URLs in inline scripts."""
    decoded = _js_text(text)
    found = [match.group(0).rstrip(_TRAILING)
             for match in _SCRIPT_URL_RE.finditer(decoded)]
    explicit: list[str] = []
    for match in _QUOTED_RE.finditer(text):
        raw = _js_text(match.group(1)).strip()
        if not raw or " " in raw or raw.startswith(("javascript:", "data:",
                                                     "blob:", "mailto:", "#")):
            continue
        extension = url_extension(raw)
        if extension not in MEDIA_EXTENSIONS and not is_media_site(raw):
            continue
        if raw.startswith(("http://", "https://", "//", "/", "./", "../")):
            found.append(raw)
        elif extension in MEDIA_EXTENSIONS:
            found.append(raw)
    for match in _MEDIA_KEY_RE.finditer(text):
        raw = _js_text(match.group(1)).strip()
        extension = url_extension(raw)
        if not raw or " " in raw or extension in PROBE_SKIP_EXTENSIONS:
            continue
        try:
            path = urlsplit(raw).path.lower()
        except ValueError:
            continue
        if path.endswith(tuple(_DOCUMENT_SUFFIXES)):
            continue
        if not extension and any(hint in path for hint in _ASSET_PATH_HINTS):
            continue
        if (raw.startswith(("http://", "https://", "//", "/", "./", "../"))
                or "/" in raw or url_extension(raw) in MEDIA_EXTENSIONS):
            try:
                explicit.append(urljoin(base, raw))
            except ValueError:
                continue
    result: list[str] = []
    for raw in found + explicit:
        try:
            result.append(urljoin(base, raw))
        except ValueError:
            continue
    return result, explicit


def crawl_page(text: str, base_url: str, *, allow_all: bool, limit: int = 400,
               keep: Callable[[str], bool] | None = None,
               transform: Callable[[str], str] | None = None
               ) -> tuple[str, list[str], list[str], list[str]]:
    """Parse a page, returning links, embedded players and explicit media.

    *transform* runs before de-duplication and the extension/media filter, so
    a LinkCrawler rewrite can turn a non-media page link into a download.
    """
    transform = transform or (lambda value: value)
    parser = PageParser(base_url)
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # malformed markup must not abort a grab
        log.debug("page parse error", exc_info=True)
    candidates = list(parser.links)
    explicit_media: set[str] = set()
    # Many players keep the media URL inside an inline script or JSON blob.
    for script in parser.scripts:
        script_urls, script_explicit = _script_media_urls(script, parser.base)
        candidates.extend(script_urls)
        for raw in script_explicit:
            url = normalize_url(raw)
            if url:
                explicit_media.add(transform(url))
    for raw in parser.media:
        url = normalize_url(raw)
        if url:
            explicit_media.add(transform(url))
    result: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        url = normalize_url(raw)
        if not url:
            continue
        url = transform(url)
        if not url or url in seen:
            continue
        if url.split("?")[0] == base_url.split("?")[0]:
            continue
        if not allow_all:
            ext = url_extension(url)
            if (ext not in MEDIA_EXTENSIONS and not is_media_site(url)
                    and not (keep is not None and keep(url))
                    and url not in explicit_media):
                continue
        seen.add(url)
        result.append(url)
        if len(result) >= limit:
            break
    return parser.title.strip(), result, parser.embeds, sorted(explicit_media)


def crawl_html(text: str, base_url: str, *, allow_all: bool, limit: int = 400,
               keep: Callable[[str], bool] | None = None,
               transform: Callable[[str], str] | None = None) -> tuple[str, list[str]]:
    title, links, _embeds, _explicit = crawl_page(
        text, base_url, allow_all=allow_all, limit=limit, keep=keep,
        transform=transform)
    return title, links


# ---------------------------------------------------------------- candidates
@dataclass
class Candidate:
    url: str
    name: str = ""
    size: int | None = None
    host: str = ""
    engine: str = "http"
    availability: str = "unknown"  # online | offline | unknown
    comment: str = ""
    referer: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def make(cls, url: str, **kwargs) -> "Candidate":
        candidate = cls(url=url, **kwargs)
        candidate.host = candidate.host or host_label(url)
        candidate.engine = candidate.engine or engine_for(url)
        fallback = (_media_name_from_url(url) if candidate.engine == "ytdlp"
                    else name_from_url(url))
        candidate.name = sanitize_filename(candidate.name or fallback, "file")
        return candidate


class Analyzer:
    """Resolves raw input into concrete download candidates."""

    def __init__(self, settings: Settings, accounts: AccountStore,
                 emit: Callable[..., None],
                 agent_log: AgentLog | None = None) -> None:
        self.settings = settings
        self.accounts = accounts
        self._emit_events = emit
        self._agent_log = agent_log
        self._stop = threading.Event()
        self._executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="analyze")
        self._futures: list = []
        self._lock = threading.Lock()
        self._cookies = CookieStore()
        self._rules = CrawlerRules.from_settings(self.settings.crawler_rules)
        # One decision per URL (and per rewritten URL).  A later rule must not
        # supplement the first match when _emit sees the rewritten candidate.
        self._rule_hits: dict[str, RuleHit] = {}
        self._rule_lock = threading.Lock()
        self._ytdlp_available = bool(find_ytdlp(self.settings.ytdlp_path))
        self._probe_count = 0
        self._probe_lock = threading.Lock()
        self._extractor_probe_count = 0
        self._extractor_probe_lock = threading.Lock()
        self._extractor_overflow_count = 0
        self._extractor_overflow_lock = threading.Lock()
        self._extractor_cap_count = 0
        self._extractor_cap_lock = threading.Lock()
        self._mine_count = 0
        self._mined: set[str] = set()
        self._mine_lock = threading.Lock()
        self._embed_count = 0
        self._embedded: set[str] = set()
        self._embed_lock = threading.Lock()
        self._probe_only_waiting: dict[str, dict[str, Any]] = {}
        self._probe_only_lock = threading.Lock()

    def _emit(self, kind: str, **payload: Any) -> None:
        """Forward an event, attaching cookies learned while reading the page.

        A player often sets a session cookie on its HTML page and then requires
        that cookie for the media URL. Keep the value with the candidate so the
        download engine can send it; the manager stores it only in memory and
        never writes it to downloads.json.
        """
        if kind == "link":
            candidate = payload.get("candidate")
            if candidate is not None:
                try:
                    cookies = self._cookies.export()
                except Exception:
                    log.debug("cookie export failed for %s", candidate.url, exc_info=True)
                    cookies = []
                if cookies:
                    candidate.meta.setdefault("cookies", cookies)
                # Every candidate, including yt-dlp playlist entries and media
                # metadata, gets the same one-shot rule decision here.  The
                # cache also keeps a rewritten URL from matching a later rule.
                hit = self._rule_hit(candidate.url)
                if hit.url != candidate.url:
                    self._rewrite_candidate(candidate, hit.url)
                headers = dict(hit.headers)
                if headers:
                    current = candidate.meta.get("headers")
                    if isinstance(current, dict):
                        headers.update({str(name): str(value)
                                        for name, value in current.items()
                                        if str(name) and str(value)})
                    candidate.meta["headers"] = headers
                    for name, value in headers.items():
                        if name.lower() == "referer" and value and not candidate.referer:
                            candidate.referer = value
        self._emit_events(kind, **payload)

    @staticmethod
    def _package_name(url: str, title: str = "", package_hint: str = "") -> str:
        """Package folder name: hint, Hugging Face repo, title, or URL."""
        if package_hint:
            return package_hint
        hf_name = huggingface_package_name(url)
        if hf_name:
            return hf_name
        if is_huggingface_host(url):
            # Non-repository Hugging Face pages can share a generic site title
            # (for example two model search pages). Keep the URL-based name
            # with its short hash so those pages stay in separate folders.
            return fallback_package_name(url)
        title = (title or "").strip()
        if title.casefold() in (host_label(url).casefold(),
                                domain_of(url).casefold()):
            title = ""
        return title or fallback_package_name(url)

    @staticmethod
    def _rewrite_candidate(candidate: Candidate, new_url: str) -> None:
        """Move a candidate to its rule target and refresh URL-derived fields."""
        old_url = candidate.url
        old_name = sanitize_filename(
            _media_name_from_url(old_url) if candidate.engine == "ytdlp"
            else name_from_url(old_url), "file")
        candidate.url = new_url
        candidate.host = host_label(new_url)
        if candidate.name == old_name:
            candidate.name = sanitize_filename(
                _media_name_from_url(new_url) if candidate.engine == "ytdlp"
                else name_from_url(new_url), "file")

    # ------------------------------------------------------------------ public
    def stop(self) -> None:
        self._stop.set()

    def run(self, urls: list[str], package_hint: str = "") -> None:
        roots: list[str] = []
        seen: set[str] = set()
        for raw in urls:
            local = Path(raw).expanduser()
            if not raw.lower().startswith(("http://", "https://")) and local.is_file():
                roots.append(str(local))
                continue
            url = normalize_url(raw)
            if url:
                url, _headers = self._apply_rules(url)
            if url and url not in seen:
                seen.add(url)
                roots.append(url)
        if not roots:
            self._emit("done", text="Nothing to check")
            return
        total = len(roots)
        for index, root in enumerate(roots):
            self._spawn(self._root, root, package_hint, index + 1, total)
        self._wait()
        self._emit("done", text="")

    # ------------------------------------------------------------------ plumbing
    def _spawn(self, fn, *args) -> None:
        if self._stop.is_set():
            return
        with self._lock:
            self._futures.append(self._executor.submit(fn, *args))

    def _wait(self) -> None:
        while True:
            with self._lock:
                pending = [future for future in self._futures if not future.done()]
            if not pending:
                break
            for future in pending:
                try:
                    future.result(timeout=0.2)
                except TimeoutError:
                    pass
                except Exception:
                    log.debug("analyze task failed", exc_info=True)
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _headers(self, url: str, referer: str = "") -> dict[str, str]:
        account = self.accounts.for_host(urlsplit(url).hostname or "")
        headers = {"User-Agent": self.settings.user_agent}
        headers.update(auth_headers_for(account))
        headers.update(self._rule_headers_for(url))
        if referer and not any(name.lower() == "referer" for name in headers):
            headers["Referer"] = referer
        return headers

    # -------------------------------------------------------------- rules
    def _rule_hit(self, url: str) -> RuleHit:
        """Return the one rule decision for *url*, applying it at most once."""
        if not url:
            return RuleHit(url=url)
        with self._rule_lock:
            hit = self._rule_hits.get(url)
            if hit is not None:
                return hit
        hit = self._rules.apply(url)
        with self._rule_lock:
            # Another crawler thread may have won the race while the regex ran.
            existing = self._rule_hits.get(url)
            if existing is not None:
                return existing
            self._rule_hits[url] = hit
            if hit.url != url:
                self._rule_hits.setdefault(
                    hit.url, RuleHit(url=hit.url, headers=dict(hit.headers),
                                     rule=hit.rule, script=hit.script))
        return hit

    def _apply_rules(self, url: str) -> tuple[str, dict[str, str]]:
        """Apply the first matching crawler rule to a URL entering the grab."""
        hit = self._rule_hit(url)
        return hit.url, dict(hit.headers)

    def _rule_headers_for(self, url: str) -> dict[str, str]:
        return dict(self._rule_hit(url).headers)

    def _script_hoster(self, url: str) -> Hoster | None:
        """The hoster driven by a built-in LinkCrawler script on *url*."""
        script_key = self._rule_hit(url).script
        script = builtin_script(script_key) if script_key else None
        if script is None or not script.hoster:
            return None
        return hoster_named(script.hoster)

    # ------------------------------------------------------------------ roots
    def _root(self, root: str, package_hint: str, index: int, total: int) -> None:
        if self._stop.is_set():
            return
        local = Path(root)
        if local.is_file():
            self._root_file(local, package_hint)
            return
        key = root
        label = host_label(root)
        self._emit("status", text=f"Checking {index}/{total}: {label}")
        hoster = self._script_hoster(root) or hoster_for(root)
        if hoster is not None:
            # The page is a file-host plugin link, not a page to crawl. Check
            # it the way JDownloader's LinkGrabber does and stop here.
            self._hoster_root(root, key, package_hint, hoster)
            return
        self._emit("package", key=key,
                   name=self._package_name(root, package_hint=package_hint),
                   source=root)

        metadata_tried = False
        if is_media_site(root):
            metadata_tried = True
            try:
                self._root_media(root, key, package_hint)
                return
            except JobError as exc:
                log.info("media probe failed for %s: %s", root, exc)
                message = str(exc)
                if message.lower().startswith("yt-dlp:"):
                    message = message.split(":", 1)[1].strip()
                no_media = "no downloadable media" in message.lower()
                if not no_media and self._page_error(message):
                    # Login/unsupported errors can still hide a public player
                    # embedded in the page. Try the same bounded crawl once;
                    # if it finds nothing, keep the original yt-dlp error.
                    page_probe = self._probe(root)
                    if (page_probe.content_type in ("text/html", "application/xhtml+xml")
                            or (root.lower().endswith((".html", ".htm"))
                                and page_probe.size and page_probe.size < 8_000_000)):
                        if self._root_page(root, key, page_probe, package_hint,
                                           no_links_status=False):
                            return
                if not no_media:
                    # Keep the yt-dlp engine: downloading the watch page as
                    # HTML would save nothing useful. The job reports the
                    # real error.
                    self._emit("link", key=key, candidate=Candidate.make(
                        root, engine="ytdlp", availability="offline",
                        comment=f"media check failed: {message}",
                        name=_media_name_from_url(root) or label,
                    ))
                    return
                # A media-domain article can have no player of its own while
                # still embedding one. Fall through to the ordinary crawl.

        extractor_tried = metadata_tried
        if not metadata_tried and self._is_probe_candidate(root):
            extractor = self._extractor_for(root)
            if extractor:
                extractor_tried = True
                # The root metadata is cached like a page-link check, so a
                # listing that also contains this URL reuses it instead of
                # launching the same yt-dlp metadata process twice.
                info = self._probe_media(
                    root, extractor=True, consume_budget=False,
                    retain_playlist=True,
                    timeout=min(60, max(30, self.settings.timeout)))
                if info is not None:
                    try:
                        self._root_media(root, key, package_hint, info=info,
                                         extractor=extractor)
                        return
                    except Exception as exc:
                        # A site extractor can own an article page whose player
                        # is optional; a failed metadata call must not hide the
                        # ordinary links the crawler can still find.
                        log.info("yt-dlp extractor %s failed for %s: %s",
                                 extractor, root, exc)

        # A failed extractor attempt already asked yt-dlp about this exact URL;
        # probing it again would burn a probe slot and another metadata run.
        if not extractor_tried and self._probe_unrecognized_page(root, key, package_hint):
            return

        probe = self._probe(root)
        if probe.error and not probe.status:
            self._emit("link", key=key, candidate=Candidate.make(
                root, availability="unknown", comment=f"unreachable: {probe.error}",
            ))
            return
        if probe.content_type in ("text/html", "application/xhtml+xml") or (
            root.lower().endswith((".html", ".htm")) and probe.size and probe.size < 8_000_000
        ):
            self._root_page(root, key, probe, package_hint)
            return

        candidate_engine = engine_for(root)
        candidate_name = (probe.filename or name_from_url(root))
        if candidate_engine == "ytdlp":
            candidate_name = _media_name_from_url(root)
        candidate = Candidate.make(
            probe.url or root,
            name=candidate_name,
            size=probe.size,
            engine=candidate_engine,
            availability=self._availability(probe),
            comment=_size_comment(probe),
            meta={"content_type": probe.content_type, "ranges": probe.ranges},
        )
        self._emit("link", key=key, candidate=candidate)

    def _hoster_info(self, url: str, hoster: Hoster, referer: str = "") -> HosterInfo:
        try:
            return inspect_link(
                hoster, url, headers=self._headers(url, referer),
                timeout=min(20, self.settings.timeout),
                proxy=self.settings.proxy, cookies=self._cookies)
        except Exception as exc:  # a failed check must not lose the link
            log.debug("hoster check failed for %s", url, exc_info=True)
            if self._agent_log is not None:
                try:
                    self._agent_log.report_plugin_failure(
                        hoster.key, f"hoster check failed: {exc}",
                        code="hoster_check_failed",
                        details={"url": url, "error_type": type(exc).__name__},
                    )
                except Exception:
                    log.warning("could not record a hoster check failure",
                                exc_info=True)
            return HosterInfo(online=None, comment=f"check failed: {exc}")

    def _hoster_candidate(self, url: str, hoster: Hoster, info: HosterInfo,
                          referer: str) -> Candidate:
        if info.online is None:
            availability = "unknown"
        else:
            availability = "online" if info.online else "offline"
        return Candidate.make(
            url, name=info.name, size=info.size, engine="http",
            availability=availability, comment=info.comment, referer=referer,
            meta={"hoster": hoster.key},
        )

    def _hoster_root(self, root: str, key: str, package_hint: str,
                     hoster: Hoster) -> None:
        info = self._hoster_info(root, hoster)
        self._emit("package", key=key,
                   name=self._package_name(root, info.name, package_hint),
                   source=root, comment=hoster.label)
        if self._stop.is_set():
            return
        self._emit("link", key=key,
                   candidate=self._hoster_candidate(root, hoster, info, ""))

    def _hoster_link(self, url: str, key: str, hoster: Hoster,
                     referer: str) -> None:
        info = self._hoster_info(url, hoster, referer)
        if self._stop.is_set():
            return
        self._emit("link", key=key,
                   candidate=self._hoster_candidate(url, hoster, info, referer))

    def _root_file(self, path: Path, package_hint: str) -> None:
        key = str(path)
        self._emit("package", key=key, name=package_hint or path.stem, source=str(path))
        if path.suffix.lower() in CONTAINER_EXTENSIONS:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                self._emit("status", text=f"Could not read {path.name}: {exc}",
                           final=True)
                return
            urls = extract_urls_from_text(text)
            if not urls:
                self._emit("status", text=f"No links found in {path.name}",
                           final=True)
            for url in urls[: self.settings.max_crawl_links]:
                self._spawn(self._crawled_link, url, key, "")
            return
        self._emit("link", key=key, candidate=Candidate.make(
            str(path), name=path.name, engine="file",
            comment="local file", availability="online",
        ))

    def _root_media(self, root: str, key: str, package_hint: str,
                    info: dict[str, Any] | None = None, *,
                    extractor: str = "", timeout: int = 90) -> None:
        if info is None:
            options = JobOptions(
                dest=Path("."), ytdlp_path=self.settings.ytdlp_path,
                cookies_browser=self.settings.ytdlp_cookies_browser,
                cookie_entries=self._cookies.export(),
                headers=self._headers(root),
                user_agent=self.settings.user_agent,
                proxy=self.settings.proxy)
            playlist = ((looks_like_playlist_url(root)
                         or (bool(extractor) and playlist_hint(root)))
                        and self.settings.expand_playlists)
            info = media_metadata(root, options, playlist=playlist, timeout=timeout)
        if not self._usable_media(info):
            # A matched extractor or a broad media-domain page can produce
            # nothing playable (e.g. a news article where the player is
            # optional). Let the crawler find the page's ordinary links.
            raise JobError("yt-dlp returned no downloadable media")
        if info.get("_type") == "playlist" and self.settings.expand_playlists:
            name = self._package_name(
                root, str(info.get("title") or ""), package_hint)
            self._emit("package", key=key, name=name, source=root,
                       comment=f"{len(info.get('entries') or [])} entries")
            for entry in playlist_entries(info):
                if self._stop.is_set():
                    return
                self._emit("link", key=key, candidate=Candidate.make(
                    entry["url"],
                    name=entry["name"],
                    size=entry.get("size"),
                    engine="ytdlp",
                    availability="unknown",
                    comment="playlist entry",
                    meta={"title": entry.get("title", "")},
                ))
            return
        description = describe_media(info)
        name = self._package_name(root, description["title"], package_hint)
        if package_hint:
            self._emit("package", key=key, name=name, source=root)
        else:
            self._emit("package", key=key, name=name,
                       source=root, comment=description["uploader"])
        comment_bits = []
        if description["duration"]:
            seconds = int(description["duration"])
            comment_bits.append(f"{seconds // 60}:{seconds % 60:02d}")
        if description["uploader"]:
            comment_bits.append(description["uploader"])
        if description["is_live"]:
            comment_bits.append("live stream")
        if extractor:
            comment_bits.append(f"{extractor} extractor")
        self._emit("link", key=key, candidate=Candidate.make(
            root,
            name=description["name"],
            size=description["size"],
            engine="ytdlp",
            availability="online" if not description["is_live"] else "unknown",
            comment="  ".join(comment_bits),
            meta={"media": description, "title": description["title"],
                  "extractor": extractor},
        ))

    def _extractor_for(self, url: str) -> str:
        """The yt-dlp extractor that owns *url*, when full matching is on."""
        if not self.settings.use_ytdlp_extractors or not self._ytdlp_available:
            return ""
        try:
            return extractor_for(url) or ""
        except Exception:
            log.debug("yt-dlp extractor lookup failed for %s", url, exc_info=True)
            return ""

    def _keep_extractor_link(self, url: str) -> bool:
        """Keep a page link that a site-specific yt-dlp extractor owns."""
        return self._is_probe_candidate(url) and bool(self._extractor_for(url))

    def _keep_page_link(self, url: str) -> bool:
        """Keep a crawled link owned by a hoster, extractor or Hugging Face.

        JDownloader's LinkCrawler keeps URLs a host plugin supports even when
        they have no file suffix; takefile/ex-load pages are such URLs.
        Hugging Face ``/resolve/`` and ``/raw/`` links are real files whatever
        their extension, so they survive the media extension filter too.
        """
        return (hoster_for(url) is not None
                or self._script_hoster(url) is not None
                or self._keep_extractor_link(url)
                or is_huggingface_file_link(url))

    @staticmethod
    def _is_probe_candidate(url: str) -> bool:
        """Only page-like URLs are worth asking yt-dlp about."""
        if is_media_site(url):
            return False
        extension = url_extension(url)
        return (extension not in MEDIA_EXTENSIONS
                and extension not in PROBE_SKIP_EXTENSIONS)

    @staticmethod
    def _probe_priority(url: str) -> int:
        path = urlsplit(url).path.lower()
        return 0 if any(hint in path for hint in PROBE_URL_HINTS) else 1

    def _probe_unrecognized_page(self, url: str, key: str, package_hint: str,
                                 *, referer: str = "", crawled: bool = False) -> bool:
        """Let opt-in yt-dlp try an unlisted page before the HTTP crawler."""
        if not self.settings.ytdlp_probe or not self._is_probe_candidate(url):
            return False
        info = self._probe_media(url, referer=referer)
        if info is None:
            return False
        try:
            if crawled:
                self._emit_crawled_media(url, key, info, referer)
            else:
                self._root_media(url, key, package_hint, info=info)
        except Exception:
            # A malformed extractor result must not cost the user the crawl.
            log.warning("could not use the yt-dlp probe result for %s", url,
                        exc_info=True)
            return False
        return True

    def _emit_crawled_media(self, url: str, key: str, info: dict[str, Any],
                            referer: str, *, extractor: str = "") -> None:
        """Add probed media to the package a container/crawl link came from."""
        comment = "page link" if referer else "container link"
        comment += f" ({extractor} extractor)" if extractor else " (yt-dlp probe)"
        if info.get("_type") == "playlist" and self.settings.expand_playlists:
            for entry in playlist_entries(info):
                if self._stop.is_set():
                    return
                self._emit("link", key=key, candidate=Candidate.make(
                    entry["url"],
                    name=entry["name"],
                    size=entry.get("size"),
                    engine="ytdlp",
                    availability="unknown",
                    comment="playlist entry (yt-dlp probe)",
                    referer=referer,
                    meta={"title": entry.get("title", "")},
                ))
            return
        description = describe_media(info)
        self._emit("link", key=key, candidate=Candidate.make(
            url,
            name=description["name"],
            size=description["size"],
            engine="ytdlp",
            availability="online" if not description["is_live"] else "unknown",
            comment=comment,
            referer=referer,
            meta={"media": description, "title": description["title"],
                  "extractor": extractor},
        ))

    def _emit_extractor_candidate(self, url: str, key: str, referer: str,
                                  extractor: str) -> None:
        """Route a container link on its extractor match alone."""
        kind = "page link" if referer else "container link"
        self._emit("link", key=key, candidate=Candidate.make(
            url, engine="ytdlp",
            comment=f"{kind} ({extractor} extractor)",
            referer=referer, meta={"extractor": extractor},
        ))

    @staticmethod
    def _usable_media(info: dict[str, Any] | None) -> bool:
        """Reject metadata that cannot produce a real download.

        yt-dlp's generic extractor happily wraps an ordinary HTML page as a
        direct ``unknown_video`` result whose URL is the page itself. Treating
        that as media would bypass the crawler and save an HTML file.
        """
        if not isinstance(info, dict):
            return False
        if info.get("_type") == "playlist":
            return bool(playlist_entries(info))
        if not (info.get("title") or info.get("id")):
            return False
        if info.get("formats"):
            return True
        extension = str(info.get("ext") or "").lower()
        if not extension or extension in ("unknown_video", "none"):
            return False
        return bool(info.get("url") or info.get("requested_formats"))

    def _probe_media(self, url: str, *, referer: str = "", extractor: bool = False,
                     overflow: bool = False, cap_overflow: bool = False,
                     timeout: int = PROBE_TIMEOUT,
                     consume_budget: bool = True,
                     retain_playlist: bool = False) -> dict[str, Any] | None:
        """Run and cache one bounded yt-dlp metadata probe for a page URL."""
        executable = find_ytdlp(self.settings.ytdlp_path)
        if not executable:
            return None
        try:
            stat = os.stat(executable)
            identity = f"{executable}:{stat.st_mtime_ns}:{stat.st_size}"
        except OSError:
            identity = executable
        playlist = playlist_hint(url) and self.settings.expand_playlists
        cookies = self._cookies.export()
        context = (referer, tuple(sorted(
            (str(item.get("domain")), str(item.get("path")),
             str(item.get("name")), str(item.get("value")) )
            for item in cookies)))
        # A successful result is shared by all contexts for this URL. A
        # negative result is only reused while the referer/cookie context is
        # unchanged; a later cookie must be allowed to unblock discovery.
        key: _ProbeKey = (url, identity, self.settings.ytdlp_cookies_browser,
                          self.settings.proxy, playlist,
                          self.settings.expand_playlists)
        with _PROBE_LOCK:
            cached = _PROBE_CACHE.get(key)
            if cached is not None:
                cached_at, info = cached
                same_context = _PROBE_CONTEXT.get(key) == context
                if info is not None or (same_context
                                        and time.monotonic() - cached_at < PROBE_NEGATIVE_TTL):
                    _PROBE_CACHE.move_to_end(key)
                    if info is not None:
                        log.info("yt-dlp probe cache hit for %s", url)
                    else:
                        log.debug("yt-dlp probe cache hit (declined) for %s", url)
                    return self._filter_probe_info(info, retain_playlist)
                _PROBE_CACHE.pop(key, None)
                _PROBE_CONTEXT.pop(key, None)
            waiter = _PROBE_INFLIGHT.get(key)
            if waiter is None:
                # Only a real spawn consumes the per-grab budget; cache hits
                # and joins of an in-flight probe must not. A root check is
                # outside every per-grab cap but still shares the cache.
                if consume_budget:
                    if cap_overflow:
                        lock, limit, label = (self._extractor_cap_lock,
                                              EXTRACTOR_CAP_PROBE_LIMIT,
                                              "extractor cap overflow")
                        count = self._extractor_cap_count
                    elif overflow:
                        lock, limit, label = (self._extractor_overflow_lock,
                                              EXTRACTOR_OVERFLOW_LIMIT, "extractor overflow")
                        count = self._extractor_overflow_count
                    elif extractor:
                        lock, limit, label = (self._extractor_probe_lock,
                                              EXTRACTOR_PROBE_LIMIT, "extractor")
                        count = self._extractor_probe_count
                    else:
                        lock, limit, label = self._probe_lock, PROBE_LIMIT, "yt-dlp"
                        count = self._probe_count
                    with lock:
                        if count >= limit:
                            log.info("%s probe limit reached; crawling %s instead",
                                     label, url)
                            return None
                        if cap_overflow:
                            self._extractor_cap_count += 1
                        elif overflow:
                            self._extractor_overflow_count += 1
                        elif extractor:
                            self._extractor_probe_count += 1
                        else:
                            self._probe_count += 1
                waiter = threading.Event()
                _PROBE_INFLIGHT[key] = waiter
                owner = True
            else:
                owner = False
        if not owner:
            # Another analyzer is already asking; share its result instead of
            # spawning a second yt-dlp for the same URL.
            waiter.wait(PROBE_TIMEOUT + 5)
            with _PROBE_LOCK:
                cached = _PROBE_CACHE.get(key)
                if cached is None:
                    return None
                cached_at, info = cached
                if info is None and time.monotonic() - cached_at >= PROBE_NEGATIVE_TTL:
                    return None
                return self._filter_probe_info(info, retain_playlist)

        info: dict[str, Any] | None = None
        try:
            options = JobOptions(
                dest=Path("."), ytdlp_path=self.settings.ytdlp_path,
                cookies_browser=self.settings.ytdlp_cookies_browser,
                cookie_entries=self._cookies.export(),
                headers=self._headers(url, referer),
                user_agent=self.settings.user_agent,
                proxy=self.settings.proxy)
            candidate = media_metadata(url, options, playlist=playlist,
                                       timeout=timeout)
            if not self._usable_media(candidate):
                log.debug("yt-dlp probe found no media at %s", url)
            else:
                # Keep the raw playlist result cached: a root may still need
                # it with expansion off, while page links filter it below.
                info = candidate
        except JobError as exc:
            log.debug("yt-dlp probe declined %s: %s", url, exc)
        except Exception:
            log.debug("yt-dlp probe failed for %s", url, exc_info=True)
        finally:
            with _PROBE_LOCK:
                _PROBE_CACHE[key] = (time.monotonic(), info)
                _PROBE_CONTEXT[key] = context
                _PROBE_CACHE.move_to_end(key)
                while len(_PROBE_CACHE) > PROBE_CACHE_SIZE:
                    old_key, _old = _PROBE_CACHE.popitem(last=False)
                    _PROBE_CONTEXT.pop(old_key, None)
                _PROBE_INFLIGHT.pop(key, None)
                waiter.set()
        if info is not None:
            log.info("yt-dlp probe accepted %s", url)
        return self._filter_probe_info(info, retain_playlist)

    def _filter_probe_info(self, info: dict[str, Any] | None,
                           retain_playlist: bool) -> dict[str, Any] | None:
        if (info is not None and not retain_playlist
                and info.get("_type") == "playlist"
                and not self.settings.expand_playlists):
            log.debug("yt-dlp probe found a playlist but expansion is off: %s",
                      info.get("webpage_url") or info.get("title") or "")
            return None
        return info

    def _root_page(self, root: str, key: str, probe: Probe, package_hint: str,
                   *, no_links_status: bool = True) -> bool:
        title, links, probe_more, embeds, explicit = self._crawl(probe.url or root)
        name = self._package_name(root, title, package_hint)
        comment = f"{len(links)} link(s) found" if links else ""
        self._emit("package", key=key, name=name, source=root, comment=comment)
        if not links and not probe_more and not embeds:
            if no_links_status:
                self._emit("status", text=f"No downloadable links on {host_label(root)}")
            return False
        if not links and probe_more:
            with self._probe_only_lock:
                self._probe_only_waiting[key] = {
                    "remaining": len(probe_more), "found": bool(embeds),
                    "name": name, "host": host_label(root),
                }
        # The default crawl intentionally keeps only media/archive links. Ask
        # yt-dlp about a few page-like links the crawler filtered out, without
        # emitting them unless the probe succeeds.
        self._spawn_crawled(links, probe_more, key, root, stream_urls=explicit)
        self._spawn_embeds(embeds, key, root)
        return True

    @staticmethod
    def _page_error(message: str) -> bool:
        """Errors where the page itself may still expose a public player."""
        lower = (message or "").lower()
        return any(hint in lower for hint in
                   ("login", "log in", "logged-in", "authentication",
                    "unsupported url"))

    def _probe_only_candidate(self, url: str, key: str, referer: str) -> None:
        url, _headers = self._apply_rules(url)
        found = False
        try:
            if not self._stop.is_set():
                found = self._probe_unrecognized_page(url, key, "", referer=referer,
                                                       crawled=True)
        finally:
            self._finish_probe_only(key, found)

    def _finish_probe_only(self, key: str, found: bool) -> None:
        """Restore the normal no-links status if every probe-only link failed."""
        with self._probe_only_lock:
            state = self._probe_only_waiting.get(key)
            if state is None:
                return
            state["found"] = state["found"] or found
            state["remaining"] -= 1
            if state["remaining"] > 0:
                return
            self._probe_only_waiting.pop(key, None)
        if not state["found"]:
            self._emit("package", key=key, name=state["name"], comment="no links found")
            self._emit("status", text=f"No downloadable links on {state['host']}")

    def _crawl(self, url: str, referer: str = ""
               ) -> tuple[str, list[str], list[str], list[str], list[str]]:
        try:
            with http_open(url, headers=self._headers(url, referer),
                           timeout=self.settings.timeout,
                           proxy=self.settings.proxy, cookies=self._cookies) as response:
                if response.status >= 400:
                    return "", [], [], [], []
                content_type = response.getheader("Content-Type") or ""
                chunks: list[bytes] = []
                size = 0
                while size < 4 * 1024 * 1024:
                    block = response.read(BLOCK)
                    if not block:
                        break
                    chunks.append(block)
                    size += len(block)
                text = _decode(b"".join(chunks), content_type)
        except (HttpError, OSError) as exc:
            log.info("crawl failed for %s: %s", url, exc)
            return "", [], [], [], []
        def rule_url(link: str) -> str:
            return self._rule_hit(link).url

        title, links, embeds, explicit = crawl_page(
            text, response.url or url,
            allow_all=self.settings.grab_all_page_links,
            limit=self.settings.max_crawl_links,
            keep=self._keep_page_link, transform=rule_url)

        def file_link(link: str) -> bool:
            return not is_huggingface_page_link(link)

        links = [link for link in links if file_link(link)]
        embeds = [link for link in embeds if file_link(link)]
        explicit = [link for link in explicit if file_link(link)]
        probe_more: list[str] = []
        if self.settings.ytdlp_probe and not self.settings.grab_all_page_links:
            _title, all_links = crawl_html(text, response.url or url, allow_all=True,
                                           limit=self.settings.max_crawl_links,
                                           transform=rule_url)
            seen = set(links)
            probe_more = [candidate for candidate in all_links
                          if candidate not in seen and self._is_probe_candidate(candidate)
                          and file_link(candidate)]
            probe_more.sort(key=self._probe_priority)
            # The root probe already owns one budget slot; reserve the rest
            # for the highest-priority page links so navigation cannot starve
            # a media-looking link under concurrent execution.
            probe_more = probe_more[:max(1, PROBE_LIMIT - 1)]
        return title, links, probe_more, embeds, explicit

    def _crawled_link(self, url: str, key: str, referer: str,
                      mine_pages: bool = True, stream: bool = False) -> None:
        if self._stop.is_set():
            return
        url, _headers = self._apply_rules(url)
        if is_huggingface_page_link(url):
            # Hugging Face viewer/navigation links are HTML pages, not files.
            # The /resolve/ or /raw/ link is the real download candidate.
            return
        hoster = self._script_hoster(url) or hoster_for(url)
        if hoster is not None:
            self._hoster_link(url, key, hoster, referer)
            return
        if is_media_site(url):
            self._emit("link", key=key, candidate=Candidate.make(
                url, engine="ytdlp", comment="page link", referer=referer,
            ))
            return
        extractor = self._extractor_for(url) if self._is_probe_candidate(url) else ""
        if extractor:
            if not referer:
                # Container/playlist links keep their direct route; only page
                # links are checked before becoming a download.
                self._emit_extractor_candidate(url, key, referer, extractor)
                return
            info = self._probe_media(url, referer=referer, extractor=True)
            if info is not None:
                # Reuse exactly the metadata that proved the media exists.
                self._emit_crawled_media(url, key, info, referer,
                                         extractor=extractor)
                return
            if mine_pages:
                # No media confirmed (or no probe available): crawl the page
                # once so its real media links can still be discovered. A path
                # hint alone is never enough to create a yt-dlp job.
                self._mine_page(url, key, referer, extractor)
            else:
                # A nested extractor page cannot start an unbounded crawl, but
                # one bounded overflow check can still prove it is a player.
                info = self._probe_media(url, referer=referer, extractor=True,
                                         overflow=True)
                if info is not None:
                    self._emit_crawled_media(url, key, info, referer,
                                             extractor=extractor)
            return
        if self._probe_unrecognized_page(url, key, "", referer=referer,
                                         crawled=True):
            return
        probe = self._probe(url, referer=referer) if self.settings.probe_links else Probe(url=url)
        extension = url_extension(url)
        if stream and (not extension or extension in STREAM_EXTENSIONS):
            engine = "ytdlp"
        else:
            engine = engine_for(url)
        name = probe.filename or name_from_url(url)
        if engine == "ytdlp":
            name = _media_name_from_url(url)
        self._emit("link", key=key, candidate=Candidate.make(
            probe.url or url,
            name=name,
            size=probe.size,
            engine=engine,
            availability=self._availability(probe) if self.settings.probe_links else "unknown",
            comment=_size_comment(probe) if self.settings.probe_links else "",
            referer=referer,
            meta={"content_type": probe.content_type, "ranges": probe.ranges},
        ))

    def _spawn_crawled(self, links: list[str], probe_more: list[str], key: str,
                       referer: str, *, mine_pages: bool = True,
                       stream_urls: list[str] | None = None) -> None:
        """Apply the normal crawler policy to a page's discovered links."""
        explicit = set(stream_urls or ())
        for url in links[: self.settings.max_crawl_links]:
            self._spawn(self._crawled_link, url, key, referer, mine_pages,
                        url in explicit)
        for url in probe_more:
            self._spawn(self._probe_only_candidate, url, key, referer)

    def _spawn_embeds(self, embeds: list[str], key: str, referer: str) -> None:
        """Follow a bounded set of iframe/player pages, including nested hops."""
        for url in embeds[:EMBED_CRAWL_LIMIT]:
            if self._stop.is_set():
                return
            if url == referer:
                continue  # a self-embed must not stop the other players
            # Media-site and extractor-owned embeds already have a direct
            # yt-dlp route; only unknown player hosts need a crawl.
            if is_media_site(url) or self._extractor_for(url):
                continue
            if url_extension(url) in MEDIA_EXTENSIONS:
                continue
            with self._embed_lock:
                if url in self._embedded:
                    continue
                if self._embed_count >= EMBED_TOTAL_LIMIT:
                    log.info("embedded-player crawl limit reached; skipping %s", url)
                    return
                self._embedded.add(url)
                self._embed_count += 1
            self._spawn(self._follow_embed, url, key, referer)

    def _follow_embed(self, url: str, key: str, referer: str) -> None:
        """Crawl one embedded player page and emit its real media links."""
        if self._stop.is_set():
            return
        url, _headers = self._apply_rules(url)
        _title, links, probe_more, embeds, explicit = self._crawl(url, referer=referer)
        if links or probe_more:
            self._spawn_crawled(links, probe_more, key, url, mine_pages=False,
                                stream_urls=explicit)
        # Some players only expose another player. Follow nested hops while
        # the existing per-page/total bounds and cycle set allow it; the
        # immediate page is the next request's Referer.
        self._spawn_embeds(embeds, key, url)

    def _mine_page(self, url: str, key: str, referer: str, extractor: str) -> None:
        """Crawl an extractor-matched page once when yt-dlp found no media."""
        capped = False
        with self._mine_lock:
            if url in self._mined:
                return
            if self._mine_count >= PAGE_MINE_LIMIT:
                capped = True
            else:
                self._mined.add(url)
                self._mine_count += 1
        if self._stop.is_set():
            return
        if capped:
            # No more HTTP page crawls, but a bounded metadata-only chance can
            # still prove this page is a player and create its job.
            log.info("page-link crawl limit reached; probing only %s", url)
            info = self._probe_media(url, referer=referer, extractor=True,
                                     cap_overflow=True)
            if info is not None:
                self._emit_crawled_media(url, key, info, referer,
                                         extractor=extractor)
            return
        _title, links, probe_more, embeds, explicit = self._crawl(url, referer=referer)
        if links or probe_more:
            # The page's ordinary links are worth checking, but they do not
            # prove this page itself has media: the overflow check still runs.
            self._spawn_crawled(links, probe_more, key, url, mine_pages=False,
                                stream_urls=explicit)
        self._spawn_embeds(embeds, key, url)
        log.debug("no media links found on extractor page %s", url)
        # The initial extractor check may have been skipped by the per-grab
        # cap. A page with nothing playable could still be a player; one
        # bounded overflow check is allowed, but only accepted metadata can
        # create a job (never a path hint). A previous definitive negative is
        # cached, so this cannot launch the same metadata process twice.
        info = self._probe_media(url, referer=referer, extractor=True, overflow=True)
        if info is not None:
            self._emit_crawled_media(url, key, info, referer, extractor=extractor)

    # ------------------------------------------------------------------ probing
    def _probe(self, url: str, referer: str = "") -> Probe:
        if not self.settings.probe_links:
            return Probe(url=url)
        headers = self._headers(url, referer)
        account = self.accounts.for_host(urlsplit(url).hostname or "")
        try:
            probe = probe_url(url, headers=headers, timeout=min(20, self.settings.timeout),
                              proxy=self.settings.proxy, cookies=self._cookies)
        except Exception as exc:  # never let one host kill a grab
            log.debug("probe failed for %s", url, exc_info=True)
            return Probe(url=url, error=str(exc))
        if account and account.premium and probe.status in (401, 403):
            probe.comment = "account rejected"
        return probe

    @staticmethod
    def _availability(probe: Probe) -> str:
        if probe.status and 200 <= probe.status < 400:
            return "online"
        if probe.status in (404, 410):
            return "offline"
        return "unknown"


def _size_comment(probe: Probe) -> str:
    """Only notes that add information — the Size column already shows the size."""
    if probe.status == 404:
        return "not found"
    if probe.status == 403:
        return "access denied"
    if probe.status == 401:
        return "login required"
    if probe.status and probe.status >= 400:
        return f"HTTP {probe.status}"
    if probe.size and not probe.ranges:
        return "no resume"
    return ""


__all__ = ["Analyzer", "Candidate", "crawl_html", "extract_urls_from_text",
           "normalize_url", "PageParser"]
