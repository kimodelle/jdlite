"""Captcha hand-off: recognise a challenge and import the session it produced.

JDLite does not solve captchas.  A challenged link is parked in a queue; the
user solves it in JDLite's embedded browser for hCaptcha or in the system
browser, then the resulting token/cookies resume the link.  This module owns
the two pure pieces of that hand-off:

* recognising a challenge page or a yt-dlp challenge error, and
* turning pasted cookies (a ``Cookie:`` header or a Netscape ``cookies.txt``)
  into the scoped entries :class:`jdlite.net.CookieStore` and yt-dlp accept.

Only the standard library is used, so the recogniser can run inside the HTTP
engine thread without Qt.
"""
from __future__ import annotations

import http.cookies
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

#: Read at most this much of a response while looking for a challenge page.
INSPECT_LIMIT = 64 * 1024
#: A pasted cookie jar is tiny; refuse an accidentally huge blob.
MAX_SESSION_TEXT = 256 * 1024
#: A widget response token is much smaller than a cookie jar.
MAX_CAPTCHA_TOKEN = 50 * 1024
#: Form field names used by supported captcha widgets for their response.
CAPTCHA_RESPONSE_FIELDS = {
    "hCaptcha": "h-captcha-response",
    "reCAPTCHA": "g-recaptcha-response",
    "Cloudflare Turnstile": "cf-turnstile-response",
}
_CAPTCHA_TOKEN_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:h-captcha-response|g-recaptcha-response|"
    r"cf-turnstile-response|captcha[-_ ]?token)[ \t]*[:=][ \t]*(.*?)[ \t]*$"
)

#: HTTP statuses that can carry a bot/captcha interstitial.
CHALLENGE_STATUSES = (401, 403, 407, 429, 503)


@dataclass(frozen=True)
class Challenge:
    """A detected challenge, with a short user-facing reason."""

    provider: str
    reason: str


# Cloudflare changes its markup often; these tokens have been stable for the
# managed-challenge and interstitial pages.  A bare "cloudflare" mention is not
# enough: normal error pages often link to it.
_CLOUDFLARE_TOKENS = (
    "cf-chl", "cf_chl", "challenge-platform", "cdn-cgi/challenge-platform",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
)
_CLOUDFLARE_PHRASES = (
    "just a moment", "checking your browser", "verifying you are human",
    "verify you are human", "ddos-guard", "checking if the site connection is secure",
)
_GENERIC_RE = re.compile(
    r"(?:name|id)=[\"']?captcha(?:[\"'/\s>]|$)"
    r"|/captcha(?:\.php|/|\.jpg|\.png|\?)"
    r"|\b(?:enter|type|solve|submit)\s+(?:the\s+)?captcha\b"
    r"|\bcaptcha\s+(?:code|image|challenge|verification)\b",
    re.IGNORECASE,
)
_FORM_RE = re.compile(r"<form\b|<input\b|<script\b", re.IGNORECASE)
_VERIFY_RE = re.compile(
    r"\b(?:challenge|verify|verification|human|robot|not\s+a\s+bot)\b",
    re.IGNORECASE,
)


def _document_text(body: bytes | str) -> str:
    if isinstance(body, bytes):
        return body[:INSPECT_LIMIT].decode("utf-8", "replace")
    return str(body or "")[:INSPECT_LIMIT]


def _looks_like_html(text: str, content_type: str) -> bool:
    ctype = (content_type or "").lower()
    if "html" in ctype or "xhtml" in ctype:
        return True
    lowered = text[:4096].lower()
    return any(tag in lowered for tag in
               ("<!doctype html", "<html", "<body", "<form", "<script"))


def classify_document(body: bytes | str, *, status: int = 0,
                      content_type: str = "") -> Challenge | None:
    """Recognise a captcha/interstitial page, or return ``None``.

    ``status`` makes the check conservative: an error status only needs a
    challenge token, while a ``200`` page must actually look like a challenge
    form.  A normal article that merely discusses captchas is not a challenge.
    """
    text = _document_text(body)
    if not text.strip() or not _looks_like_html(text, content_type):
        return None
    lowered = text.lower()
    strong_status = status in CHALLENGE_STATUSES

    if "cf-turnstile" in lowered or "challenges.cloudflare.com/turnstile" in lowered:
        if strong_status or _VERIFY_RE.search(lowered) or "challenge" in lowered:
            return Challenge("Cloudflare Turnstile", "Cloudflare Turnstile challenge")
        return None
    # The managed-challenge markers identify Cloudflare more strongly than a
    # reCAPTCHA widget embedded in a custom interstitial, so they win.
    if any(token in lowered for token in _CLOUDFLARE_TOKENS):
        return Challenge("Cloudflare", "Cloudflare browser check")
    if "hcaptcha" in lowered or "h-captcha" in lowered:
        if strong_status or (_VERIFY_RE.search(lowered) and _FORM_RE.search(lowered)):
            return Challenge("hCaptcha", "hCaptcha challenge")
        return None
    if "g-recaptcha" in lowered or "recaptcha" in lowered:
        if strong_status or (_VERIFY_RE.search(lowered) and _FORM_RE.search(lowered)):
            return Challenge("reCAPTCHA", "reCAPTCHA challenge")
        return None
    if any(phrase in lowered for phrase in _CLOUDFLARE_PHRASES):
        if strong_status or "cloudflare" in lowered or "challenge" in lowered:
            return Challenge("Cloudflare", "Cloudflare browser check")
    if _GENERIC_RE.search(lowered) and (strong_status or _FORM_RE.search(lowered)):
        return Challenge("Captcha", "Captcha required")
    return None


def classify_headers(headers) -> Challenge | None:
    """Recognise challenge signalling headers that do not need a body.

    Cloudflare marks a managed challenge with ``cf-mitigated: challenge``;
    AWS WAF uses ``x-amzn-waf-action``.  These are stronger than a body scan
    and also cover an empty challenge response.
    """
    def value(name: str) -> str:
        try:
            found = headers.get(name)
            if found is None and hasattr(headers, "items"):
                # Plain dicts (tests, adapters) are not case-insensitive like
                # an HTTPMessage, so compare their keys ourselves.
                for key, candidate in headers.items():
                    if str(key).lower() == name:
                        found = candidate
                        break
            return str(found or "").strip().lower()
        except Exception:
            return ""

    if value("cf-mitigated") in ("challenge", "captcha"):
        return Challenge("Cloudflare", "Cloudflare browser check")
    if value("x-amzn-waf-action") in ("challenge", "captcha"):
        return Challenge("AWS WAF", "AWS WAF browser check")
    return None


def classify_error(message: str) -> Challenge | None:
    """Recognise a captcha/bot-check failure reported by yt-dlp."""
    text = (message or "").lower()
    if not text:
        return None
    if "sign in to confirm" in text and "bot" in text:
        return Challenge("YouTube", "YouTube sign-in check")
    if "captcha" in text:
        if "hcaptcha" in text or "h-captcha" in text:
            return Challenge("hCaptcha", "hCaptcha challenge")
        if "recaptcha" in text or "g-recaptcha" in text:
            return Challenge("reCAPTCHA", "reCAPTCHA challenge")
        return Challenge("Captcha", "Captcha required")
    if "cloudflare" in text and any(word in text for word in
                                    ("challenge", "verify", "blocked",
                                     "attention required", "unusual traffic")):
        return Challenge("Cloudflare", "Cloudflare browser check")
    if any(phrase in text for phrase in
           ("verify you are human", "are you a robot", "not a robot",
            "confirm you're not a bot", "confirm you are not a bot",
            "unusual traffic", "human verification")):
        return Challenge("Browser", "Browser verification required")
    return None


def captcha_response_field(provider: str) -> str:
    """Form field that carries a response token for *provider*, if any."""
    return CAPTCHA_RESPONSE_FIELDS.get((provider or "").strip(), "")


# --------------------------------------------------------------------- sessions
def _cookie_applies(host: str, domain: str, host_only: bool) -> bool:
    host = (host or "").lower()
    domain = (domain or "").lower().lstrip(".")
    if not host or not domain:
        return False
    if host_only:
        return host == domain
    return host == domain or host.endswith("." + domain)


def _entry(name: str, value: str, domain: str, *, path: str = "/",
           secure: bool = False, host_only: bool = True,
           expires: float = 0.0) -> dict:
    return {
        "name": str(name),
        "value": str(value),
        "domain": str(domain).lower().lstrip("."),
        "path": path if str(path).startswith("/") else "/",
        "secure": bool(secure),
        "host_only": bool(host_only),
        "expires": float(expires or 0.0),
    }


def _looks_like_netscape(text: str) -> bool:
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.lower().startswith(("# netscape http cookie file",
                                    "# http cookie file")):
        return True
    checked = 0
    for line in stripped.splitlines():
        if not line.strip():
            continue
        checked += 1
        if line.count("\t") == 6:
            return True
        if checked >= 20:
            break
    return False


def _parse_netscape(text: str) -> tuple[list[dict], str]:
    entries: list[dict] = []
    now = time.time()
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        # Firefox and several extensions mark HttpOnly cookies like this.
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        if line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, include, path, secure, expires, name, value = fields
        domain = domain.strip().lower().lstrip(".")
        name = name.strip()
        if not domain or not name:
            continue
        host_only = include.strip().upper() != "TRUE"
        try:
            expires_at = float(expires.strip() or 0)
        except ValueError:
            expires_at = 0.0
        if expires_at and expires_at <= now:
            continue
        entries.append(_entry(
            name, value, domain,
            path=path.strip() or "/",
            secure=secure.strip().upper() == "TRUE",
            host_only=host_only,
            expires=expires_at,
        ))
    if not entries:
        return [], "No cookies found in that Netscape cookie file."
    return entries, ""


def _parse_header(text: str, host: str, scheme: str) -> tuple[list[dict], str]:
    raw = text.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1]
    if "=" not in raw:
        return [], ("That does not look like a session. Paste the site's "
                    "cookies as name=value; … or a Netscape cookies.txt.")
    lines = [line.strip().rstrip(";") for line in raw.splitlines() if line.strip()]
    raw = "; ".join(lines)
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(raw)
    except http.cookies.CookieError as exc:
        return [], f"That cookie header could not be read: {exc}"
    entries: list[dict] = []
    for name, morsel in jar.items():
        if not name or not morsel.value:
            continue
        entries.append(_entry(
            name, morsel.value, host,
            path="/", secure=scheme == "https", host_only=True,
        ))
    if not entries:
        return [], ("No cookies found in that session. Paste the site's "
                    "cookies as name=value; … or a Netscape cookies.txt.")
    return entries, ""


def parse_session(text: str, url: str) -> tuple[list[dict], str]:
    """Parse pasted cookies and scope them to ``url``'s host.

    Returns ``(entries, error)``.  Entries for unrelated domains in a full
    browser export are ignored, and an export with no cookie for this host is
    refused instead of storing irrelevant credentials.
    """
    text = (text or "").strip("\ufeff \t\r\n")
    if not text:
        return [], ("Paste the cookies from the solved browser session, or "
                    "load a Netscape cookies.txt.")
    if len(text) > MAX_SESSION_TEXT:
        return [], "That session is too large."
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        return [], "The challenged link has no host to scope the session to."
    if _looks_like_netscape(text):
        entries, error = _parse_netscape(text)
    else:
        entries, error = _parse_header(text, host, parts.scheme.lower())
    if error:
        return [], error
    scoped = [item for item in entries
              if _cookie_applies(host, item["domain"], item["host_only"])]
    if not scoped:
        return [], f"No cookies for {host} were found in that session."
    return merge_entries([], scoped), ""


def merge_entries(existing, new) -> list[dict]:
    """Merge cookie snapshots, with the newer value winning per cookie."""
    merged: dict[tuple[str, str, str], dict] = {}
    for item in list(existing or []) + list(new or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        domain = str(item.get("domain") or "").lower().lstrip(".")
        if not name or not domain:
            continue
        path = str(item.get("path") or "/")
        key = (name.lower(), domain, path)
        merged[key] = dict(item)
    return list(merged.values())


def parse_challenge_input(text: str, url: str) -> tuple[list[dict], str, str]:
    """Split pasted hand-off text into cookie entries and a captcha token.

    Accepts cookie session text, a token line such as
    ``h-captcha-response=TOKEN``, or both together.  Returns
    ``(entries, token, error)``; a non-empty error means nothing can be used.
    """
    raw = str(text or "").strip("\ufeff \t\r\n")
    if not raw:
        return [], "", ("Paste the cookies from the solved browser session, "
                         "or a captcha token.")
    if len(raw) > MAX_SESSION_TEXT:
        return [], "", "That session is too large."
    token = ""
    kept: list[str] = []
    for line in raw.splitlines():
        match = _CAPTCHA_TOKEN_LINE_RE.match(line)
        if match:
            value = match.group(1).strip().strip("\"'")
            if value:
                token = value
            continue
        kept.append(line)
    session_text = "\n".join(kept).strip()
    if token and (len(token) > MAX_CAPTCHA_TOKEN
                  or any(ord(ch) < 32 or ord(ch) == 127 for ch in token)):
        return [], "", "That captcha token is not valid."
    entries: list[dict] = []
    if session_text:
        entries, error = parse_session(session_text, url)
        if error:
            return [], "", error
    if not entries and not token:
        return [], "", ("Paste the cookies from the solved browser session, "
                         "or a captcha token.")
    return entries, token, ""


__all__ = [
    "CAPTCHA_RESPONSE_FIELDS",
    "CHALLENGE_STATUSES",
    "Challenge",
    "INSPECT_LIMIT",
    "MAX_CAPTCHA_TOKEN",
    "MAX_SESSION_TEXT",
    "captcha_response_field",
    "classify_document",
    "classify_error",
    "classify_headers",
    "merge_entries",
    "parse_challenge_input",
    "parse_session",
]
