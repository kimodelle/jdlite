"""HTTP plumbing: a tiny redirect/cookie aware client, range probes, rate limiting
and the small formatting helpers the UI needs.

Only the standard library is used so the application has no runtime dependencies
beyond Qt itself.
"""
from __future__ import annotations

import base64
import glob
import http.client
import http.cookies
import re
import ssl
import stat
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, unquote_to_bytes, urlencode, urljoin, urlsplit

from .config import DEFAULT_USER_AGENT

BLOCK = 64 * 1024


def same_content(first: Path, second: Path) -> bool:
    """True when both paths are regular files holding identical bytes.

    Deliberately a direct comparison: a stat-based cache would answer from
    path/size/mtime and can vouch for a different file.
    """
    try:
        left_stat = first.stat()
        right_stat = second.stat()
        if not (stat.S_ISREG(left_stat.st_mode)
                and stat.S_ISREG(right_stat.st_mode)):
            return False
        if left_stat.st_size != right_stat.st_size:
            return False
        with open(first, "rb") as left, open(second, "rb") as right:
            while True:
                a = left.read(BLOCK)
                b = right.read(BLOCK)
                if a != b:
                    return False
                if not a:
                    return True
    except OSError:
        return False

_CT_EXTENSIONS = {
    "video/mp4": ".mp4",
    "video/x-matroska": ".mkv",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "video/mp2t": ".ts",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-7z-compressed": ".7z",
    "application/x-rar-compressed": ".rar",
    "application/vnd.rar": ".rar",
    "application/x-tar": ".tar",
    "application/epub+zip": ".epub",
    "application/x-bittorrent": ".torrent",
}

#: Playlist/manifest formats that need a stream-capable downloader, not a
#: plain HTTP file save.
STREAM_EXTENSIONS = {".m3u8", ".mpd", ".f4m"}

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v", ".flv", ".ts",
    ".mpg", ".mpeg",
}

MEDIA_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v", ".flv", ".ts", ".mpg", ".mpeg",
    ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aac", ".wma",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg",
    ".pdf", ".epub", ".mobi", ".cbz", ".cbr",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz", ".iso", ".apk",
    ".exe", ".msi", ".deb", ".rpm", ".appimage", ".torrent", ".srt", ".vtt",
    ".m3u", ".m3u8", ".mpd", ".f4m", ".pls", ".cue", ".nfo", ".json", ".bin", ".dat", ".img",
    ".dmg", ".jar", ".pkg", ".snap", ".flatpakref", ".sig", ".asc", ".par2",
}

CONTAINER_EXTENSIONS = (
    ".txt", ".html", ".htm", ".m3u", ".m3u8", ".url", ".webloc", ".pls",
    ".json",
)


# ------------------------------------------------------------------ formatting
def format_size(size: int | float | None) -> str:
    if size is None:
        return "?"
    value = float(size)
    if value < 0:
        return "?"
    units = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024.0
        index += 1
    if index == 0:
        return f"{int(value)} B"
    if value >= 100:
        return f"{value:.0f} {units[index]}"
    if value >= 10:
        return f"{value:.1f} {units[index]}"
    return f"{value:.2f} {units[index]}"


def format_speed(bps: float | None) -> str:
    if not bps or bps <= 0:
        return "0 B/s"
    return f"{format_size(bps)}/s"


def format_eta(seconds: float | None) -> str:
    if seconds is None:
        return "\u2014"
    if seconds <= 0:
        return "0s"
    seconds = int(seconds)
    if seconds >= 86400:
        days, seconds = divmod(seconds, 86400)
        return f"{days}d {seconds // 3600}h"
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def format_timestamp(value: float | None) -> str:
    if not value:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value))


_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')


def sanitize_filename(name: str, fallback: str = "download") -> str:
    """Make a string safe as a single path component (no traversal, no separators)."""
    name = (name or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    name = _INVALID_FILENAME_CHARS.sub("_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    name = name.replace("..", ".") if name not in (".", "..") else "_"
    if not name or name in (".", ".."):
        name = fallback
    if len(name) > 180:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 10:
            name = stem[:170].rstrip() + "." + ext
        else:
            name = name[:180].rstrip()
    return name or fallback


def unique_path(path: Path, taken: set[str] | frozenset[str] | None = None) -> Path:
    """Return ``path`` or ``name (1).ext`` … avoiding disk entries and ``taken``."""
    taken = taken if taken is not None else set()
    candidate = path
    stem, suffix = path.stem, path.suffix
    counter = 1
    while candidate.exists() or str(candidate) in taken:
        candidate = path.with_name(f"{stem} ({counter}){suffix}")
        counter += 1
        if counter > 9999:
            break
    return candidate


_MEDIA_SIDECARS = {".part", ".ytdl", ".temp"}


def media_sibling_paths(dest: Path) -> list[Path]:
    """Existing files a ``name.%(ext)s`` output could collide with."""
    if dest.suffix:
        return []
    matches: list[Path] = []
    try:
        candidates = dest.parent.glob(glob.escape(dest.name) + ".*")
    except OSError:
        return matches
    for path in candidates:
        if path.suffix.lower() in _MEDIA_SIDECARS:
            continue
        try:
            if path.is_file():
                matches.append(path)
        except OSError:
            continue
    return matches


def unique_media_path(dest: Path, taken: set[str] | frozenset[str] | None = None,
                      *, ignore: str = "") -> Path:
    """A destination that cannot reuse an old yt-dlp output or a reserved path.

    An extensionless candidate is written with ``name.%(ext)s``, so an existing
    ``name.mp4`` is a collision even though ``name`` itself does not exist.
    ``taken`` may contain the caller's own reservation; ``ignore`` excludes it.
    """
    reserved = {path for path in (taken or ()) if path != ignore}
    if dest.suffix:
        return unique_path(dest, reserved)
    stem = dest.stem
    candidate = dest
    counter = 1
    while (candidate.exists() or str(candidate) in reserved
           or media_sibling_paths(candidate)
           or any(path.startswith(str(candidate) + ".") for path in reserved)):
        candidate = dest.with_name(f"{stem} ({counter})")
        counter += 1
        if counter > 9999:
            break
    return candidate


def extension_for_content_type(content_type: str) -> str:
    return _CT_EXTENSIONS.get((content_type or "").split(";")[0].strip().lower(), "")


def ts_source_output_name(
    name: str,
    package_name: str,
    *,
    folder: str = "",
    content_type: str = "",
    media_ext: str = "",
) -> str:
    """Name an otherwise-nameless discovered ``ts`` video after its folder.

    Streaming pages often expose a source whose URL ends in ``/ts``. Its
    basename says nothing about the video, so use the package folder's name as
    the output stem while retaining the video extension reported by the URL,
    Content-Type or yt-dlp metadata. Audio and unrelated filenames are left
    alone.
    """
    candidate = Path(name)
    if candidate.stem.casefold() != "ts":
        return name

    signed = candidate.suffix.lower()
    content_suffix = extension_for_content_type(content_type)
    known = media_ext.lower().lstrip(".")
    media_suffix = f".{known}" if known else ""
    if signed:
        # A real name is only replaced when at least one signal says video.
        if not ({signed, content_suffix, media_suffix} & VIDEO_EXTENSIONS):
            return name
        suffix = next((item for item in (signed, content_suffix, media_suffix)
                       if item in VIDEO_EXTENSIONS), "")
    else:
        # An explicit player can expose a bare ``/ts`` and answer range
        # requests with application/octet-stream. That nameless media source
        # still needs the folder name; audio is never given this treatment.
        if (content_type or "").lower().startswith(("audio/", "image/")):
            return name
        suffix = next((item for item in (content_suffix, media_suffix)
                       if item in VIDEO_EXTENSIONS), "")

    folder_name = Path(folder).name if folder else package_name
    folder_name = sanitize_filename(folder_name or package_name, "")
    if not folder_name:
        return name
    if suffix and folder_name.casefold().endswith(suffix):
        return folder_name
    return folder_name + suffix


def url_extension(url: str) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:
        return ""
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return ""
    return "." + name.rsplit(".", 1)[-1].lower()


# ------------------------------------------------------------------ rate limit
class RateLimiter:
    """Token bucket shared by every connection of a job.

    ``consume`` blocks until the requested amount can be sent.  It returns False
    as soon as ``stop`` is set so a paused or cancelled job unblocks quickly.
    """

    def __init__(self, rate: int = 0) -> None:
        self._rate = int(rate or 0)
        self._tokens = 0.0
        self._last = time.monotonic()
        self._lock = threading.Condition()

    @property
    def rate(self) -> int:
        return self._rate

    def set_rate(self, rate: int) -> None:
        with self._lock:
            self._rate = int(rate or 0)
            self._tokens = 0.0
            self._last = time.monotonic()
            self._lock.notify_all()

    def consume(self, amount: int, stop: threading.Event | None = None) -> bool:
        if amount <= 0:
            return True
        if self._rate <= 0:
            return not (stop is not None and stop.is_set())
        remaining = float(amount)
        while remaining > 0:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._last
                self._last = now
                capacity = max(self._rate * 0.5, 32768.0)
                self._tokens = min(capacity, self._tokens + elapsed * self._rate)
                if self._tokens >= remaining:
                    self._tokens -= remaining
                    return True
                remaining -= self._tokens
                self._tokens = 0.0
                wait = remaining / self._rate
                self._lock.wait(timeout=min(max(wait, 0.005), 0.2))
            if stop is not None and stop.is_set():
                return False
        return True


# ------------------------------------------------------------------ cookies
@dataclass
class Cookie:
    name: str
    value: str
    domain: str
    path: str = "/"
    secure: bool = False
    host_only: bool = True
    expires: float = 0.0  # epoch seconds; 0 means a session cookie


def _cookie_default_path(request_path: str) -> str:
    if not request_path or not request_path.startswith("/"):
        return "/"
    if request_path.count("/") <= 1:
        return "/"
    return request_path.rsplit("/", 1)[0] or "/"


def _cookie_expiry(morsel) -> float:
    max_age = morsel.get("max-age")
    if max_age is not None:
        try:
            return time.time() + int(max_age)
        except (TypeError, ValueError):
            pass
    expires = morsel.get("expires")
    if expires:
        try:
            return parsedate_to_datetime(expires).timestamp()
        except (TypeError, ValueError, OverflowError):
            pass
    return 0.0


def _cookie_path_matches(request_path: str, cookie_path: str) -> bool:
    if request_path == cookie_path:
        return True
    if not request_path.startswith(cookie_path):
        return False
    return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"


class CookieStore:
    """Thread-safe cookie jar honouring domain, path, Secure and expiry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cookies: dict[tuple[str, str, str], Cookie] = {}

    def update(self, headers, url: str) -> None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not host:
            return
        values = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else None
        if not values:
            single = headers.get("Set-Cookie") if hasattr(headers, "get") else None
            values = [single] if single else []
        if not values:
            return
        now = time.time()
        with self._lock:
            for header_value in values:
                jar = http.cookies.SimpleCookie()
                try:
                    jar.load(header_value)
                except http.cookies.CookieError:
                    continue
                for name, morsel in jar.items():
                    domain_attr = (morsel.get("domain") or "").lstrip(".").lower()
                    if domain_attr and not (host == domain_attr or
                                            host.endswith("." + domain_attr)):
                        continue  # a cookie for an unrelated domain is ignored
                    domain = domain_attr or host
                    path = morsel.get("path") or _cookie_default_path(parts.path or "/")
                    key = (domain, path, name)
                    expires = _cookie_expiry(morsel)
                    if expires and expires <= now:
                        self._cookies.pop(key, None)
                        continue
                    self._cookies[key] = Cookie(
                        name=name, value=morsel.value, domain=domain, path=path,
                        secure=bool(morsel.get("secure")),
                        host_only=not domain_attr, expires=expires,
                    )

    def header_for(self, url: str) -> str:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not host:
            return ""
        secure = parts.scheme.lower() == "https"
        request_path = parts.path or "/"
        now = time.time()
        pairs: list[str] = []
        with self._lock:
            for key, cookie in list(self._cookies.items()):
                if cookie.expires and cookie.expires <= now:
                    del self._cookies[key]
                    continue
                if cookie.host_only:
                    if host != cookie.domain:
                        continue
                elif not (host == cookie.domain or host.endswith("." + cookie.domain)):
                    continue
                if cookie.secure and not secure:
                    continue
                if not _cookie_path_matches(request_path, cookie.path):
                    continue
                pairs.append(f"{cookie.name}={cookie.value}")
        return "; ".join(pairs)

    def export(self) -> list[dict]:
        """Portable snapshot including domain/path/Secure/expiry attributes."""
        now = time.time()
        with self._lock:
            for key, cookie in list(self._cookies.items()):
                if cookie.expires and cookie.expires <= now:
                    del self._cookies[key]
            return [
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path,
                    "secure": cookie.secure,
                    "host_only": cookie.host_only,
                    "expires": cookie.expires,
                }
                for cookie in self._cookies.values()
            ]

    def import_entries(self, entries) -> None:
        """Load a snapshot produced by :meth:`export`, discarding malformed ones."""
        now = time.time()
        with self._lock:
            for item in entries or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                domain = str(item.get("domain") or "").lower().lstrip(".")
                if not name or not domain:
                    continue
                try:
                    expires = float(item.get("expires") or 0)
                except (TypeError, ValueError):
                    expires = 0.0
                if expires and expires <= now:
                    continue
                path = str(item.get("path") or "/")
                if not path.startswith("/"):
                    path = "/"
                cookie = Cookie(
                    name=name, value=str(item.get("value") or ""),
                    domain=domain, path=path,
                    secure=bool(item.get("secure")),
                    host_only=bool(item.get("host_only", True)),
                    expires=expires,
                )
                self._cookies[(domain, path, name)] = cookie

    def clear(self) -> None:
        with self._lock:
            self._cookies.clear()


# ------------------------------------------------------------------ HTTP client
class HttpError(Exception):
    pass


def _proxy_parts(proxy: str):
    if not proxy:
        return None
    if "://" not in proxy:
        proxy = "http://" + proxy
    try:
        parts = urlsplit(proxy)
        # Read the port now, so a bad proxy is reported before any connection.
        parts.port
        host = parts.hostname
    except ValueError as exc:
        raise HttpError(f"invalid proxy: {exc}") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise HttpError(f"unsupported proxy scheme: {parts.scheme or '(none)'}")
    if not host:
        # A nonempty proxy with no host must not fall back to a direct
        # connection; that would silently bypass the configured proxy.
        raise HttpError("invalid proxy: no host")
    return parts


def _basic_auth(user: str, password: str) -> str:
    token = base64.b64encode(f"{unquote(user)}:{unquote(password)}".encode()).decode()
    return "Basic " + token


def _open_connection(scheme: str, host: str, port: int, proxy: str, timeout: float):
    proxy_parts = _proxy_parts(proxy)
    context = ssl.create_default_context()
    if proxy_parts:
        proxy_host = proxy_parts.hostname
        proxy_port = proxy_parts.port or 8080
        if scheme == "https":
            connection = http.client.HTTPSConnection(
                proxy_host, proxy_port, timeout=timeout, context=context
            )
            headers = {}
            if proxy_parts.username:
                headers["Proxy-Authorization"] = _basic_auth(
                    proxy_parts.username, proxy_parts.password or ""
                )
            connection.set_tunnel(host, port, headers=headers)
            return connection
        return http.client.HTTPConnection(proxy_host, proxy_port, timeout=timeout)
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    return http.client.HTTPConnection(host, port, timeout=timeout)


class Response:
    __slots__ = ("conn", "raw", "url")

    def __init__(self, conn, raw, url: str) -> None:
        self.conn = conn
        self.raw = raw
        self.url = url

    @property
    def status(self) -> int:
        return int(self.raw.status)

    @property
    def reason(self) -> str:
        return str(self.raw.reason or "")

    def getheader(self, name: str, default=None):
        return self.raw.getheader(name, default)

    @property
    def headers(self):
        return self.raw.headers

    def read(self, amount: int = -1) -> bytes:
        return self.raw.read(amount)

    def close(self) -> None:
        try:
            self.raw.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *exc_info) -> bool:
        self.close()
        return False


#: Redirect requests keep only ordinary request headers.  Custom headers
#: (for example a rule's X-API-Key) belong to the origin they were configured
#: for and must not follow a redirect to another host.
_SAFE_REDIRECT_HEADERS = frozenset({
    "accept", "accept-encoding", "connection", "cookie", "referer",
    "range", "user-agent",
})


def _url_origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    if scheme not in ("http", "https") or not host:
        return None
    return (scheme, host.lower(), port)


def strip_cross_origin_headers(headers: dict[str, str], from_url: str,
                               to_url: str) -> None:
    """Drop custom and credential headers when *to_url* changes origin.

    A hoster-resolved direct URL is a fresh request, so it has no redirect
    history. Do not send the original page host's credentials or custom
    LinkCrawler headers to a different host.
    """
    if _url_origin(from_url) == _url_origin(to_url):
        return
    for name in list(headers):
        if name.lower() not in _SAFE_REDIRECT_HEADERS:
            headers.pop(name, None)
    for name in ("authorization", "cookie", "proxy-authorization"):
        for key in [key for key in headers if key.lower() == name]:
            headers.pop(key, None)


def http_open(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    method: str = "GET",
    data: dict[str, str] | list[tuple[str, str]] | bytes | None = None,
    timeout: float = 40.0,
    proxy: str = "",
    cookies: CookieStore | None = None,
    max_redirects: int = 8,
) -> Response:
    """Open ``url`` following redirects, keeping cookies when a jar is given.

    ``data`` sends a form body (a mapping, field pairs or raw bytes).  Like a
    browser and JDownloader's browser, a POST that answers 301/302/303 is
    repeated as a GET without the body; 307/308 keep the POST.
    """
    body: bytes | None = None
    if data is not None:
        if isinstance(data, bytes):
            body = data
        else:
            body = urlencode(list(data.items()) if isinstance(data, dict) else data)
            body = body.encode("utf-8")
    base_headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    if headers:
        base_headers.update({key: value for key, value in headers.items() if value})
    if body is not None:
        base_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    current = url
    origin: tuple[str, str, int] | None = None
    for _hop in range(max_redirects + 1):
        try:
            parts = urlsplit(current)
            scheme = parts.scheme.lower()
            host = parts.hostname
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise HttpError(f"invalid URL: {exc}") from exc
        if scheme not in ("http", "https"):
            raise HttpError(f"unsupported URL scheme: {parts.scheme or '(none)'}")
        if not host:
            raise HttpError("URL has no host")
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        absolute = f"{scheme}://{parts.netloc}{target}"

        this_origin = (scheme, host.lower(), port)
        conn = _open_connection(scheme, host, port, proxy, timeout)
        request_headers = dict(base_headers)
        if origin is not None and this_origin != origin:
            # Credentials and explicitly supplied cookies stay with the origin
            # they were meant for, even when a server redirects elsewhere.
            # Cookies are scoped by host, not port, so a same-host redirect
            # (including a CDN port change) keeps the explicit Cookie header.
            for name in list(request_headers):
                if name.lower() not in _SAFE_REDIRECT_HEADERS:
                    request_headers.pop(name, None)
            for name in ("Authorization", "Cookie", "Proxy-Authorization"):
                if (name == "Cookie" and host.lower() == origin[1]
                        and this_origin[0] == origin[0]):
                    continue  # same-host, same-scheme redirect (e.g. CDN port)
                request_headers.pop(name, None)
        if origin is None:
            origin = this_origin
        if cookies is not None:
            cookie = cookies.header_for(current)
            if cookie:
                request_headers["Cookie"] = cookie
        request_target = absolute if (proxy and scheme == "http") else target
        if proxy and scheme == "http":
            # Plain HTTP goes through the proxy in absolute-form, so its
            # credentials belong on the request itself (HTTPS uses a tunnel).
            proxy_parts = _proxy_parts(proxy)
            if proxy_parts and proxy_parts.username:
                request_headers["Proxy-Authorization"] = _basic_auth(
                    proxy_parts.username, proxy_parts.password or "")
        try:
            conn.request(method, request_target, body=body,
                         headers=request_headers)
            raw = conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            raise HttpError(str(exc) or exc.__class__.__name__) from exc
        if cookies is not None:
            cookies.update(raw.headers, current)
        if raw.status in (301, 302, 303, 307, 308):
            location = raw.getheader("Location")
            if location:
                try:
                    raw.read()
                except Exception:
                    pass
                conn.close()
                try:
                    current = urljoin(current, location)
                except ValueError as exc:
                    raise HttpError(f"invalid redirect URL: {exc}") from exc
                if raw.status == 303 or (method == "POST"
                                         and raw.status in (301, 302)):
                    method = "GET"
                    body = None
                    base_headers.pop("Content-Type", None)
                continue
        return Response(conn, raw, current)
    raise HttpError("too many redirects")


# ------------------------------------------------------------------ probing
@dataclass
class Probe:
    url: str = ""
    status: int = 0
    size: int | None = None
    filename: str = ""
    content_type: str = ""
    ranges: bool = False
    etag: str = ""
    last_modified: str = ""
    error: str = ""

    @property
    def online(self) -> bool:
        return 200 <= self.status < 400


_FILENAME_STAR = re.compile(r"filename\*\s*=\s*([^']*)''([^;]+)", re.IGNORECASE)
_FILENAME_QUOTED = re.compile(r'filename\s*=\s*"([^"]+)"', re.IGNORECASE)
_FILENAME_BARE = re.compile(r"filename\s*=\s*([^;]+)", re.IGNORECASE)


def filename_from_headers(headers, url: str) -> str:
    disposition = headers.get("Content-Disposition") or ""
    if disposition:
        match = _FILENAME_STAR.search(disposition)
        if match:
            charset = (match.group(1) or "utf-8").strip().lower()
            raw = unquote_to_bytes(match.group(2).strip().strip('"'))
            try:
                return raw.decode(charset)
            except (LookupError, UnicodeError):
                return raw.decode("utf-8", "replace") or unquote(match.group(2))
        match = _FILENAME_QUOTED.search(disposition) or _FILENAME_BARE.search(disposition)
        if match:
            return unquote(match.group(1).strip().strip('"'))
    path = unquote(urlsplit(url).path)
    return path.rsplit("/", 1)[-1] if "/" in path else path.lstrip("/")


def name_from_url(url: str) -> str:
    try:
        path = unquote(urlsplit(url).path)
    except ValueError:
        return ""
    segment = path.rstrip("/").rsplit("/", 1)[-1] if path else ""
    return sanitize_filename(segment, fallback="")


def _size_from_content_range(value: str | None) -> int | None:
    if not value:
        return None
    match = re.search(r"/\s*(\d+)\s*$", value)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def probe_url(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    proxy: str = "",
    cookies: CookieStore | None = None,
) -> Probe:
    """Ask the server about size, name and range support.

    A HEAD request is tried first; hosts that reject HEAD get a one byte ranged
    GET, which also proves whether resume is possible.
    """
    info = Probe(url=url)
    merged = dict(headers or {})

    def fill(response: Response) -> None:
        info.status = response.status
        info.content_type = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
        info.etag = response.getheader("ETag") or ""
        info.last_modified = response.getheader("Last-Modified") or ""
        info.filename = filename_from_headers(response.headers, response.url or url)
        length = response.getheader("Content-Length")
        if length and str(length).strip().isdigit():
            info.size = int(str(length).strip())
        info.ranges = (response.getheader("Accept-Ranges") or "").lower() == "bytes"

    try:
        with http_open(url, headers=merged, method="HEAD", timeout=timeout,
                       proxy=proxy, cookies=cookies) as response:
            fill(response)
    except HttpError as exc:
        info.error = str(exc)

    if info.status >= 400 or info.size is None or info.size == 0:
        ranged = dict(merged)
        ranged["Range"] = "bytes=0-0"
        try:
            with http_open(url, headers=ranged, timeout=timeout,
                           proxy=proxy, cookies=cookies) as response:
                fill(response)
                if response.status == 206:
                    total = _size_from_content_range(response.getheader("Content-Range"))
                    if total is not None:
                        info.size = total
                    info.ranges = True
                elif response.status == 416:
                    total = _size_from_content_range(response.getheader("Content-Range"))
                    if total == 0:
                        # A range probe cannot ask for one byte of an empty
                        # file, but the file itself is valid and downloadable.
                        info.status = 200
                        info.size = 0
                        info.ranges = False
                        info.error = ""
                elif response.status == 200:
                    info.ranges = False
                if not info.filename:
                    info.filename = filename_from_headers(response.headers, response.url or url)
                if not info.content_type:
                    info.content_type = (
                        (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
                    )
                info.error = "" if info.status < 400 else f"HTTP {info.status}"
        except HttpError as exc:
            if not info.error:
                info.error = str(exc)

    if not info.filename:
        info.filename = name_from_url(url)
    return info
