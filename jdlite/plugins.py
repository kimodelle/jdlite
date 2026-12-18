"""Host detection: which engine serves a URL and how a host is displayed."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import unquote, urlsplit

from .net import STREAM_EXTENSIONS, sanitize_filename, url_extension

#: Domains handled by yt-dlp (media sites with their own protocols).
MEDIA_DOMAINS = {
    "youtube.com", "youtu.be", "m.youtube.com", "music.youtube.com",
    "vimeo.com", "dailymotion.com", "dai.ly", "soundcloud.com", "bandcamp.com",
    "twitch.tv", "clips.twitch.tv", "twitter.com", "x.com", "instagram.com",
    "tiktok.com", "facebook.com", "fb.watch", "reddit.com", "redd.it",
    "bilibili.com", "b23.tv", "rumble.com", "odysee.com", "lbry.tv",
    "nicovideo.jp", "vk.com", "ok.ru", "bitchute.com",
    "streamable.com", "imgur.com", "gfycat.com", "pinterest.com",
    "archive.org", "mixcloud.com", "audiomack.com", "deezer.com",
    "crunchyroll.com", "udemy.com", "ted.com", "bbc.co.uk", "cnn.com",
    "arte.tv", "mewe.com", "likee.video", "triller.co", "kwai.com",
}

#: Nice display names for hosts that would otherwise show a bare domain.
HOST_NAMES = {
    "youtube.com": "YouTube",
    "music.youtube.com": "YouTube Music",
    "youtu.be": "YouTube",
    "vimeo.com": "Vimeo",
    "soundcloud.com": "SoundCloud",
    "dailymotion.com": "Dailymotion",
    "twitch.tv": "Twitch",
    "twitter.com": "X (Twitter)",
    "x.com": "X (Twitter)",
    "instagram.com": "Instagram",
    "tiktok.com": "TikTok",
    "facebook.com": "Facebook",
    "reddit.com": "Reddit",
    "bilibili.com": "Bilibili",
    "archive.org": "Internet Archive",
    "bandcamp.com": "Bandcamp",
    "mega.nz": "MEGA",
    "takefile.link": "Takefile",
    "filecheck.link": "Takefile",
    "ex-load.com": "Ex-Load",
    "1fichier.com": "1fichier",
    "rapidgator.net": "Rapidgator",
    "uploaded.net": "Uploaded",
    "mediafire.com": "MediaFire",
    "drive.google.com": "Google Drive",
    "dropbox.com": "Dropbox",
    "pixeldrain.com": "Pixeldrain",
    "gofile.io": "Gofile",
    "sendspace.com": "Sendspace",
    "zippyshare.com": "Zippyshare",
    "dailymotion.com": "Dailymotion",
    "github.com": "GitHub",
    "sourceforge.net": "SourceForge",
    "kernel.org": "kernel.org",
    "debian.org": "Debian",
    "archlinux.org": "Arch Linux",
    "artixlinux.org": "Artix Linux",
    "wikipedia.org": "Wikipedia",
}

#: URLs that are usually a single media page, never a plain file.
_PLAYLIST_HINTS = ("/playlist", "/playlists/", "/sets/", "/album/", "/channel/",
                   "/c/", "/user/", "/@", "/videos")


def domain_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def matches(host: str, domains: set[str]) -> bool:
    for domain in domains:
        if host == domain or host.endswith("." + domain):
            return True
    return False


def host_label(url: str) -> str:
    host = domain_of(url)
    if not host:
        return "local"
    for suffix in (host, ".".join(host.split(".")[-2:])):
        if suffix in HOST_NAMES:
            return HOST_NAMES[suffix]
    return host


_HF_HOSTS = {"huggingface.co", "hf.co"}
#: Top-level Hugging Face routes that are not a repository owner.
_HF_RESERVED = {
    "about", "agents", "api", "assets", "audio", "auth", "avatars",
    "benchmarks", "blog", "brand", "careers", "changelog", "chat",
    "collections",
    "computer-vision", "course", "docs", "enterprise", "events", "front",
    "hardware", "image", "inference", "inference-endpoints", "join",
    "learn", "llm", "login", "logout", "mcp", "models", "multimodal",
    "new", "nlp", "notifications", "organizations", "papers", "posts",
    "press", "pricing", "privacy", "pro", "reinforcement-learning",
    "robotics", "search", "security", "settings", "speech", "sponsors",
    "static", "storage", "support", "tabular", "tasks", "terms-of-service",
    "text", "video",
}
#: Hugging Face repository route prefixes. Models have no prefix.
_HF_KINDS = ("datasets", "spaces", "kernels", "containers")
#: Hugging Face owner and repository names contain no spaces or slashes.
_HF_NAME_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$")


_HF_PAGE_ROUTES = {"blob", "tree", "blame", "commits", "edit", "delete"}
_HF_FILE_ROUTES = {"resolve", "raw"}


def _huggingface_route(url: str) -> tuple[str, list[str], int] | None:
    """Return repository kind, decoded path segments and page-route index.

    The route index is the position of a repository page route such as
    ``blob`` or ``resolve``. Model URLs have no kind prefix.
    """
    if not is_huggingface_host(url):
        return None
    try:
        path = urlsplit(url).path or ""
    except ValueError:
        return None
    segments = [unquote(part) for part in path.split("/") if part]
    if not segments:
        return None
    first = segments[0].lower()
    if first in _HF_KINDS:
        if len(segments) < 3:
            return None
        return first, segments, 3
    if first in _HF_RESERVED or len(segments) < 2:
        return None
    return "", segments, 2


def huggingface_package_name(url: str) -> str:
    """Accurate folder name for a Hugging Face repository URL, or empty.

    Model links use ``owner - model``. Other repository kinds (datasets,
    spaces, kernels, containers) keep their route prefix. The `` - ``
    separator cannot occur inside a Hugging Face owner or repository name,
    so distinct repositories never share a folder. Extra routes such as
    ``/tree/main/dir`` or ``/resolve/main/file`` belong to the same repository
    folder.
    """
    route = _huggingface_route(url)
    if route is None:
        return ""
    kind, segments, _route_index = route
    owner = segments[1] if kind else segments[0]
    repo = segments[2] if kind else segments[1]
    if not (_HF_NAME_RE.fullmatch(owner) and _HF_NAME_RE.fullmatch(repo)):
        return ""
    return sanitize_filename(" - ".join(part for part in (kind, owner, repo) if part), "")


def fallback_package_name(url: str) -> str:
    """Readable URL-based package folder name, unique even without a title.

    A short hash of the full URL keeps same-path pages apart and keeps the
    name unique after long paths are shortened.
    """
    host = sanitize_filename(host_label(url), "page")
    try:
        parts = urlsplit(url)
    except ValueError:
        return host
    segments: list[str] = []
    for raw in (parts.path or "").split("/"):
        if not raw:
            continue
        segment = sanitize_filename(unquote(raw), "")
        if segment:
            segments.append(segment)
    readable = "_".join([host] + segments)
    if len(readable) > 170:
        readable = readable[:170].rstrip("._- ")
    readable = readable or host
    digest = hashlib.sha256(
        (url or "").encode("utf-8", "replace")).hexdigest()[:8]
    return f"{readable}_{digest}"


def is_huggingface_host(url: str) -> bool:
    """True for huggingface.co, www.huggingface.co and the hf.co alias."""
    return domain_of(url) in _HF_HOSTS


def _huggingface_route_segment(url: str) -> str:
    """Return the repository page route segment, or empty when absent."""
    route = _huggingface_route(url)
    if route is None:
        return ""
    _kind, segments, route_index = route
    if len(segments) <= route_index:
        return ""
    return segments[route_index].lower()


def is_huggingface_page_link(url: str) -> bool:
    """True for Hugging Face repository viewer and navigation HTML pages.

    Tree pages list both a file's viewer page and the real ``/resolve/``
    download link. Blob pages also link to history, blame, edit and delete
    pages. Those links return HTML, not file bytes, so they must not become
    download candidates.
    """
    return _huggingface_route_segment(url) in _HF_PAGE_ROUTES


def is_huggingface_file_link(url: str) -> bool:
    """True for Hugging Face repository file download links.

    A ``/resolve/`` or ``/raw/`` link returns file bytes whatever its suffix.
    Model files such as ``.safetensors``, ``.txt`` and ``.h5`` must not be
    dropped by the page crawler's media extension filter.
    """
    return _huggingface_route_segment(url) in _HF_FILE_ROUTES


def package_name_for_url(url: str) -> str:
    """Best URL-derived folder name when no page title is available."""
    return huggingface_package_name(url) or fallback_package_name(url)


def is_media_site(url: str) -> bool:
    return matches(domain_of(url), MEDIA_DOMAINS)


def engine_for(url: str) -> str:
    if is_media_site(url) or url_extension(url) in STREAM_EXTENSIONS:
        return "ytdlp"
    return "http"


def playlist_hint(url: str) -> bool:
    lower = url.lower()
    if "list=" in lower and "watch?v=" not in lower:
        return True
    parts = urlsplit(lower)
    path = parts.path
    if any(hint in path for hint in _PLAYLIST_HINTS):
        return "watch" not in path
    return False


def looks_like_playlist_url(url: str) -> bool:
    return is_media_site(url) and playlist_hint(url)
