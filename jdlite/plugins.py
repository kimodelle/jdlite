"""Host detection: which engine serves a URL and how a host is displayed."""
from __future__ import annotations

from urllib.parse import urlsplit

from .net import STREAM_EXTENSIONS, url_extension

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
