"""Hoster plugins for XFileSharingPro sites: takefile and ex-load.

JDownloader serves both hosts with ``XFileSharingProBasic`` subclasses
(``TakefileLink`` and ``ExLoadCom``).  This module copies the parts of that
page flow a free (anonymous) download needs:

* recognise the file page (including embed and short URL forms),
* read the file name, size and availability without downloading,
* submit the free-download form (``op=download1``),
* read the *plaintext* captcha ex-load puts in the page markup,
* wait the countdown and submit the confirm form (``op=download2``),
* read the direct URL from the redirect, an anchor or the page markup.

JDLite does not solve captcha images or browser widgets.  Such a page raises
:class:`JobChallenge`, so the browser hand-off parks the link; after the user
solves it, pasted session cookies and/or a widget response token
(``h-captcha-response``, ``g-recaptcha-response`` or
``cf-turnstile-response``) let the flow continue.  Premium logins are not
implemented; only the anonymous free flow is copied.
"""
from __future__ import annotations

import html as html_module
import logging
import os
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from .captcha import (captcha_response_field, classify_document,
                      classify_headers)
from .engines import (JobCancelled, JobChallenge, JobError, JobPassword,
                      JobPasswordRejected, JobStopped)
from .net import CookieStore, HttpError, http_open

log = logging.getLogger(__name__)

#: A download page is small; never buffer an accidental file response.
BODY_LIMIT = 4 * 1024 * 1024
#: Longest countdown JDLite will sit through.  Beyond this the page is likely
#: hostile or broken; JDownloader would wait, a desktop app should say why not.
WAIT_LIMIT = 300
#: JDownloader's download2 loop tries the form, then two fresh versions of it.
DOWNLOAD2_ATTEMPTS = 3
#: Names XFileSharingPro uses for its file-password input.
_PASSWORD_FIELD_NAMES = ("password", "pass", "passwd")
_WRONG_PASSWORD_RE = re.compile(
    r"\b(?:wrong|incorrect|invalid|bad)\s+password\b"
    r"|\bpassword\s+(?:is\s+)?(?:wrong|incorrect|invalid)\b"
    r"|\bpassword\s+(?:is\s+)?not\s+correct\b"
    r"|\b(?:the\s+)?password\s+you\s+entered\s+is\s+"
    r"(?:wrong|incorrect|invalid|not\s+correct)\b"
    r"|\bpassword\s+(?:was\s+)?rejected\b",
    re.I,
)


def _host_owns(host: str, domains: Iterable[str]) -> bool:
    host = (host or "").lower().lstrip(".")
    for domain in domains:
        if host == domain or host.endswith("." + domain):
            return True
    return False


def _decode(data: bytes, content_type: str) -> str:
    charset = "utf-8"
    match = re.search(r"charset=([\w-]+)", content_type or "", re.IGNORECASE)
    if match:
        charset = match.group(1)
    try:
        return data.decode(charset, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def _strip_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", text or "")


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", html_module.unescape(_strip_tags(text))).strip()


# ------------------------------------------------------------------ registry
#: The same XFS page shapes JDownloader's getDefaultAnnotationPatternPart()
#: accepts: /d/<id>, /d/<12>, /e/<12>, /embed-<12>.html, /<12>[/name].
_XFS_PATH_RE = re.compile(
    r"^/(?:"
    r"d/[A-Za-z0-9]+"
    r"|(?:d|e)/[a-z0-9]{12}"
    r"|embed-[a-z0-9]{12}\.html"
    r"|[a-z0-9]{12}(?:/[^/]+(?:\.html)?)?"
    r")/?$"
)
_EXLOAD_SPECIAL_PATH_RE = re.compile(r"^/dl/?$")
_FILE_ID_RE = re.compile(r"[a-z0-9]{12}", re.IGNORECASE)


@dataclass(frozen=True)
class Hoster:
    """One supported file host, matching JDownloader's plugin domains."""

    key: str
    label: str
    domains: tuple[str, ...]
    #: ex-load accepts an old ``/dl?op=download1&id=<id>`` link type.
    special: bool = False

    def owns(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        if not _host_owns(parts.hostname or "", self.domains):
            return False
        if self.special and _special_id(parts) is not None:
            return True
        return bool(_XFS_PATH_RE.match(parts.path or "/"))

    def content_url(self, url: str) -> str:
        """The normal file page, as JDownloader's getContentURL() builds it.

        Embed links and the ex-load ``/dl?...`` link open the ordinary page;
        ``www.`` is dropped because the plugins use the main site domain.
        """
        try:
            parts = urlsplit(url)
        except ValueError:
            return url
        path = parts.path or "/"
        query = parts.query
        special = _special_id(parts) if self.special else None
        if special:
            path, query = "/" + special, ""
        else:
            embed = re.match(r"^/embed-([a-z0-9]{12})\.html/?$", path,
                             re.IGNORECASE)
            short = re.match(r"^/e/([a-z0-9]{12})/?$", path, re.IGNORECASE)
            if embed:
                path = "/" + embed.group(1).lower()
            elif short:
                # JDownloader's getNormalizedDownloadURL() sends an /e/ embed
                # to the /d/ download page and an embed-*.html page to /<id>.
                path = "/d/" + short.group(1).lower()
        host = (parts.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return urlunsplit((parts.scheme or "https", host, path, query, ""))


def _special_id(parts) -> str | None:
    if not _EXLOAD_SPECIAL_PATH_RE.match(parts.path or "/"):
        return None
    try:
        query = parse_qs(parts.query)
    except ValueError:
        return None
    if (query.get("op") or [""])[0].lower() != "download1":
        return None
    file_id = (query.get("id") or [""])[0]
    return file_id if _FILE_ID_RE.fullmatch(file_id) else None


TAKEFILE = Hoster(
    key="takefile",
    label="Takefile",
    domains=("takefile.link", "filecheck.link"),
)
EXLOAD = Hoster(
    key="exload",
    label="Ex-Load",
    domains=("ex-load.com",),
    special=True,
)
HOSTERS = (TAKEFILE, EXLOAD)


def hoster_for(url: str) -> Hoster | None:
    """The plugin that serves *url*, or ``None`` for every other host."""
    for hoster in HOSTERS:
        if hoster.owns(url):
            return hoster
    return None


def hoster_named(key: str) -> Hoster | None:
    for hoster in HOSTERS:
        if hoster.key == key:
            return hoster
    return None


# ------------------------------------------------------------------ page info
_NAME_PATTERNS = (
    re.compile(r"""name=["']fname["'][^>]*value=["']([^"']+)["']""", re.I),
    re.compile(r"""value=["']([^"']+)["'][^>]*name=["']fname["']""", re.I),
    re.compile(r"""class=["']dfilename["'][^>]*>\s*(?:<div>)?\s*([^<>"']*?)\s*</""",
               re.I),
    re.compile(r"""id=["']dfilename["'][^>]*>\s*(?:<div>)?\s*([^<>"']*?)\s*</""",
               re.I),
    re.compile(r"""<h2>\s*Download\s+File\s*(?:<(?:span|b)[^>]*>)?\s*(.+?)\s*</(?:span|b|h2)>""",
               re.I | re.S),
    re.compile(r"""<h4[^>]*>\s*Download\s+([^<]*?)\s*</h\d>""", re.I),
    re.compile(r"""<h1[^>]*>\s*([^<>]{1,200}?)\s*</h1>""", re.I | re.S),
    re.compile(r"""Filename:?\s*(?:<[^>]+>\s*)+?([^<>"']+)""", re.I),
)
_SIZE_BYTES_RE = re.compile(
    r"""name=["']filesize["'][^>]*value=["'](\d{1,15})["']""", re.I)
_SIZE_BYTES_REVERSED_RE = re.compile(
    r"""value=["'](\d{1,15})["'][^>]*name=["']filesize["']""", re.I)
_SIZE_TEXT_RE = re.compile(
    r"""(?:File\s*)?Size\s*:?\s*(?:</?[^>]+>\s*)*([0-9][0-9.,]*\s*(?:TB|GB|MB|KB|B))\b""",
    re.I)
_SIZE_CLASS_RE = re.compile(
    r"""class=["'][^"']*(?:file)?size[^"']*["'][^>]*>\s*([0-9][0-9.,]*\s*(?:TB|GB|MB|KB|B))\b""",
    re.I)
_SIZE_SMALL_RE = re.compile(
    r"""class=["'][^"']*small-mono[^"']*["'][^>]*>\s*([0-9][0-9.,]*\s*(?:TB|GB|MB|KB|B))\b""",
    re.I)
_SIZE_LABEL_RE = re.compile(
    r"""\bsize\s*:?\s*(?:</?[^>]+>\s*)*([0-9][0-9.,]*\s*(?:TB|GB|MB|KB|B))\b""",
    re.I)
_SIZE_SHAREBOX_RE = re.compile(
    r"""([0-9][0-9.,]*\s*(?:TB|GB|MB|KB|B))(?:\s*\[/URL\]|\s*</a>)""", re.I)
_SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3,
               "TB": 1024 ** 4}
_OFFLINE_RE = re.compile(
    r"\bfile\s+not\s+found\b"
    r"|\bno\s+such\s+file\b"
    r"|\bfile\s+(?:was|has\s+been)\s+(?:deleted|removed)\b"
    r"|\bfile\s+(?:has\s+)?expired\b"
    r"|\bcould\s+not\s+be\s+found\b"
    r"|\bfile\s+(?:is\s+)?no\s+longer\s+(?:available|exists)\b"
    r"|\bthe\s+file\s+you\s+were\s+looking\s+for\s+could\s+not\s+be\s+found\b",
    re.I)
_INVALID_FILE_RE = re.compile(
    r"\bfile\s+(?:is\s+)?not\s+valid\b"
    r"|\bnot\s+a\s+valid\s+file\b"
    r"|\binvalid\s+file\b"
    r"|\bfile\s+(?:is\s+)?invalid\b"
    r"|\bfile\s+(?:id|link|code)\s+(?:is\s+)?(?:not\s+valid|invalid)\b",
    re.I)
_PAID_RE = re.compile(
    r"\bthis\s+file\s+is\s+(?:available\s+)?(?:only\s+)?for\s+premium\s+users?\s+only\b"
    r"|\bavailable\s+for\s+premium\s+users?\s+only\b"
    r"|\bthis\s+file\s+is\s+(?:only\s+)?for\s+premium(?:\s+users?)?\b"
    r"|\bavailable\s+only\s+for\s+premium\s+(?:members?|users?)\b"
    r"|\bfile\s+is\s+available\s+only\s+for\s+premium\s+users?\b"
    r"|\bthis\s+video\s+is\s+available\s+for\s+premium\s+users?\s+only\b"
    r"|\bthis\s+file\s+(?:can|can\s+only|only\s+can)\s+be\s+downloaded\s+by\s+premium\b"
    r"|\byou\s+can\s+download\s+files\s+up\s+to\b.{0,100}\bonly\b"
    r"|\bthe\s+file\s+you\s+requested\s+reached\s+max\s+downloads\s+limit\s+for\s+free\s+users\b"
    r"|\bthis\s+file\s+reached\s+max\s+downloads\s+limit\b"
    r"|\bupgrade\s+your\s+account\s+to\s+download\s+(?:larger|bigger)\s+files\b",
    re.I)
_PAID_RAW_RE = re.compile(
    r"""class=["'][^"']*\bprice\b[^"']*["']"""
    r"""|>\s*Premium\s+Only\s*<""",
    re.I)
_EXPIRED_SESSION_RE = re.compile(
    r"\bexpired\s+download\s+session\b|\bdownload\s+session\s+(?:has\s+)?expired\b"
    r"|\bsession\s+expired\b",
    re.I)
_LIMIT_RE = re.compile(
    r"\byou\s+have\s+to\s+wait\b[^.!\n]{0,100}"
    r"|\byou\s+have\s+reached\s+the\s+(?:download(?:-|\s+)?limit|maximum\s+limit)\b[^.!\n]{0,100}"
    r"|\bdownload\s+limit\s+reached\b[^.!\n]{0,100}"
    r"|\byou(?:'re|\s+are)\s+using\s+all\s+download\s+slots\b[^.!\n]{0,100}",
    re.I)
_ERROR_BOX_RE = re.compile(
    r"""<(?:div|p|span)[^>]*class=["'][^"']*(?:\berr\b|error|alert-danger|alert-warning|msgp-card|invalid-feedback)[^"']*["'][^>]*>(.*?)</(?:div|p|span)>""",
    re.I | re.S)
_ERROR_CARD_RE = re.compile(
    r"""<h1[^>]*>\s*Error\s*</h1>\s*(?:<[^>]+>\s*)*([^<]{1,240})""",
    re.I | re.S)
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def _visible_text(text: str) -> str:
    """Strip markup, scripts and styles so messages match across tags."""
    cleaned = _HTML_COMMENT_RE.sub(" ", text or "")
    cleaned = _SCRIPT_STYLE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", html_module.unescape(cleaned)).strip()


def is_premium_only(text: str) -> bool:
    """True for a file page that offers only a paid/premium download."""
    return bool(_PAID_RAW_RE.search(text or "")
                or _PAID_RE.search(_visible_text(text)))


def is_invalid_file(text: str) -> bool:
    """True for a page that says the file/link is not valid."""
    return _INVALID_FILE_RE.search(_visible_text(text)) is not None


@dataclass(frozen=True)
class PageSituation:
    """What a file-host page says at this step of the free flow."""

    kind: str = "ok"
    message: str = ""
    wait_seconds: int = 0


def _plausible_filename(value: str) -> bool:
    name = _clean_text(value)
    if not name or len(name) > 200:
        return False
    if any(token in name.lower() for token in
           ("file not found", "download file", "javascript", "http://",
            "https://", "not available")):
        return False
    extension = os.path.splitext(name)[1]
    return bool(re.fullmatch(r"\.[A-Za-z0-9]{1,12}", extension))


def _parse_size(value: str) -> int | None:
    match = re.search(r"([0-9][0-9.,]*)\s*(TB|GB|MB|KB|B)\b", value or "",
                      re.IGNORECASE)
    if not match:
        return None
    raw = match.group(1).replace(" ", "")
    if "," in raw and "." in raw:
        # 1,234.5 -> thousands separator; 1.234,5 -> decimal comma.
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif raw.count(",") == 1 and len(raw.rsplit(",", 1)[1]) <= 2:
        raw = raw.replace(",", ".")
    else:
        raw = raw.replace(",", "")
    try:
        number = float(raw)
    except ValueError:
        return None
    factor = _SIZE_UNITS.get(match.group(2).upper())
    if factor is None or number <= 0:
        return None
    return int(number * factor)


def page_file_info(text: str) -> tuple[str, int | None]:
    """Read the name and size XFS shows before a download starts."""
    name = ""
    for pattern in _NAME_PATTERNS:
        match = pattern.search(text or "")
        if match and _plausible_filename(match.group(1)):
            name = _clean_text(match.group(1))
            break
    size: int | None = None
    for pattern in (_SIZE_BYTES_RE, _SIZE_BYTES_REVERSED_RE):
        match = pattern.search(text or "")
        if match:
            try:
                size = int(match.group(1))
            except ValueError:
                size = None
            if size:
                break
    if not size:
        for pattern in (_SIZE_TEXT_RE, _SIZE_CLASS_RE, _SIZE_SMALL_RE,
                        _SIZE_LABEL_RE, _SIZE_SHAREBOX_RE):
            match = pattern.search(text or "")
            if match:
                size = _parse_size(match.group(1))
                if size:
                    break
    return name, size


def _page_error(text: str) -> str:
    match = _ERROR_BOX_RE.search(text or "")
    if match:
        message = _clean_text(match.group(1))
        if message and len(message) <= 240:
            return message
    match = _ERROR_CARD_RE.search(text or "")
    if match:
        message = _clean_text(match.group(1))
        if message and len(message) <= 240:
            return message
    return ""


def detect_page(text: str, *, status: int = 200, url: str = "") -> PageSituation:
    """Classify the current file-host page for the free-download flow.

    The rules cover the current ex-load markup and the older XFileSharingPro
    layouts: gone/invalid files, premium-only pages, expired sessions, limit
    and server messages, and the countdown before link generation.
    """
    if status in (404, 410):
        return PageSituation("offline", f"HTTP {status}")
    path = ""
    try:
        path = (urlsplit(url).path or "").lower()
    except ValueError:
        pass
    if path.startswith("/upgrade"):
        return PageSituation("offline", "removed")
    if path.startswith("/premium"):
        return PageSituation("premium", "premium only")
    visible = _visible_text(text)
    if _INVALID_FILE_RE.search(visible):
        return PageSituation("invalid", "file not valid")
    if _OFFLINE_RE.search(visible):
        name, _size = page_file_info(text)
        forms = parse_forms(text)
        if not (name or _download1_form(forms) is not None
                or _download2_form(forms) is not None):
            message = ("no such file" if re.search(r"\bno\s+such\s+file\b", visible, re.I)
                       else "file not found")
            return PageSituation("offline", message)
    if is_premium_only(text):
        return PageSituation("premium", "premium only")
    if _EXPIRED_SESSION_RE.search(visible):
        return PageSituation("expired", "expired download session")
    if re.search(r"\bwrong\s+captcha\b", visible, re.I):
        return PageSituation("captcha_error", "wrong captcha")
    if re.search(r"\bskipped\s+countdown\b", visible, re.I):
        return PageSituation("error", "countdown skipped")
    limit = _LIMIT_RE.search(visible)
    if limit:
        return PageSituation("limit", limit.group(0).strip()[:140])
    if re.search(r"\berror\s+happened\s+when\s+generating\s+download\s+link\b",
                 visible, re.I):
        return PageSituation("error", "download link generation failed")
    if re.search(r"\bserver\s+is\s+under\s+maintenance\b|\bunder\s+maintenance\b",
                 visible, re.I):
        return PageSituation("error", "server is under maintenance")
    if re.search(r"\bfile\s+was\s+locked\s+by\s+administrator\b", visible, re.I):
        return PageSituation("error", "file was locked by administrator")
    if re.search(r"\bdownloads?\s+(?:\w+\s+)?(?:is\s+|are\s+)?disabled\b",
                 visible, re.I):
        match = re.search(r"\bdownloads?\s+(?:are\s+|is\s+)?disabled[^.!\n]{0,100}",
                          visible, re.I)
        return PageSituation("error", (match.group(0) if match else "downloads disabled").strip()[:140])
    seconds = wait_seconds(text)
    if seconds:
        return PageSituation("countdown", f"{seconds} s countdown", seconds)
    forms = parse_forms(text)
    if (forms or re.search(r"\bfree-dl-trigger\b|\bdownloadbtn\b", text or "", re.I)):
        return PageSituation("free")
    return PageSituation("ok")


# ------------------------------------------------------------------ forms
@dataclass
class Form:
    name: str = ""
    action: str = ""
    method: str = "post"
    fields: list[tuple[str, str]] = field(default_factory=list)
    markup: str = ""

    def get(self, key: str) -> str:
        value = ""
        for name, item in self.fields:
            if name.lower() == key.lower():
                value = item
        return value

    def has(self, key: str) -> bool:
        return any(name.lower() == key.lower() for name, _value in self.fields)

    def set(self, key: str, value: str) -> None:
        self.fields = [(name, item) for name, item in self.fields
                       if name.lower() != key.lower()]
        self.fields.append((key, value))


class _FormParser(HTMLParser):
    """Collect forms, inputs, selects and textareas the way a browser submits."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[Form] = []
        self._form: Form | None = None
        self._select: dict[str, Any] | None = None
        self._option: dict[str, Any] | None = None
        self._textarea: tuple[str, str] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        values = {str(name).lower(): (value or "") for name, value in attrs}
        if tag == "form":
            self._form = Form(
                name=values.get("name", ""),
                action=values.get("action", ""),
                method=(values.get("method") or "post").lower(),
            )
            self.forms.append(self._form)
            return
        if self._form is None:
            return
        markup = self.get_starttag_text() or ""
        if len(self._form.markup) < 200_000:
            self._form.markup += markup
        if tag == "input":
            kind = (values.get("type") or "text").lower()
            name = values.get("name", "")
            if not name or kind in ("submit", "button", "image", "reset", "file"):
                return
            if kind in ("checkbox", "radio") and "checked" not in values:
                return
            self._form.fields.append((name, values.get("value", "")))
        elif tag == "select":
            self._select = {"name": values.get("name", ""), "options": []}
        elif tag == "option" and self._select is not None:
            self._finish_option()
            self._option = {"value": values.get("value"),
                            "selected": "selected" in values, "text": ""}
        elif tag == "textarea":
            self._textarea = (values.get("name", ""), "")

    def handle_startendtag(self, tag: str, attrs) -> None:
        # ``<input ... />`` and ``<option ... />`` have no end tag of their own.
        self.handle_starttag(tag, attrs)
        if tag == "option":
            self._finish_option()

    def handle_data(self, data: str) -> None:
        if self._textarea is not None:
            name, text = self._textarea
            self._textarea = (name, text + data)
        if self._option is not None:
            self._option["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "option":
            self._finish_option()
        elif tag == "select":
            self._finish_select()
        elif tag == "textarea":
            self._finish_textarea()
        elif tag == "form":
            self._finish_select()
            self._finish_textarea()
            self._form = None

    def close(self) -> None:
        super().close()
        self._finish_select()
        self._finish_textarea()

    def _finish_option(self) -> None:
        if self._select is None or self._option is None:
            return
        self._select["options"].append(self._option)
        self._option = None

    def _finish_select(self) -> None:
        self._finish_option()
        select = self._select
        self._select = None
        if self._form is None or select is None or not select["name"]:
            return
        options = select["options"]
        if not options:
            return
        chosen = next((item for item in options if item["selected"]), options[0])
        value = chosen["value"]
        if value is None:
            value = chosen["text"].strip()
        self._form.fields.append((select["name"], str(value)))

    def _finish_textarea(self) -> None:
        textarea = self._textarea
        self._textarea = None
        if self._form is not None and textarea is not None and textarea[0]:
            self._form.fields.append((textarea[0], textarea[1].strip()))


def parse_forms(text: str) -> list[Form]:
    parser = _FormParser()
    try:
        parser.feed(text or "")
        parser.close()
    except Exception:  # malformed markup must not stop the resolution
        log.debug("form parse error", exc_info=True)
    return parser.forms


def _download1_form(forms: list[Form]) -> Form | None:
    for form in forms:
        if form.get("op").lower() == "download1":
            # JDownloader removes the premium button and always adds the free
            # method, so a form that only offered premium still works.
            form.fields = [(name, value) for name, value in form.fields
                           if name.lower() != "method_premium"]
            if not form.get("method_free"):
                form.set("method_free", "Free Download")
            return form
    return None


def _download2_form(forms: list[Form]) -> Form | None:
    # JDownloader: first a download form that carries a method_* field, then
    # the form named F1, then the plain op=download2 form.  A download1 form
    # must never be picked: submitting it again would repeat step one.
    for form in forms:
        op = form.get("op").lower()
        if op == "download1":
            continue
        if "download" in op and (form.has("method_free")
                                 or form.has("method_premium")):
            return form
    for form in forms:
        if form.get("op").lower() == "download2":
            return form
    for form in forms:
        op = form.get("op").lower()
        if form.name.lower() == "f1" and "download" in op and op != "download1":
            return form
    return None


def _password_field(form: Form) -> str:
    """The form's password input name, or an empty string.

    JDownloader's handlePassword() tests the form for a ``password`` input.
    XFS layouts also use ``pass`` and ``passwd``; keep the original case so
    the submitted form matches the page.
    """
    for name, _value in form.fields:
        if name.lower() in _PASSWORD_FIELD_NAMES:
            return name
    return ""


def _is_download_form(form: Form) -> bool:
    return form.get("op").lower() in ("download1", "download2")


# ------------------------------------------------------------------ captcha
_PLAIN_MARKER = ";background:#ccc;text-align"
_PLAIN_SPAN_RE = re.compile(
    r"""<span[^>]*\bstyle\s*=\s*["'][^"']*\bpadding-left\s*:\s*(\d+)px[^"']*\bpadding-top\s*:\s*\d+px[^"']*["'][^>]*>\s*(&#(?:x?[0-9a-fA-F]+);|[^<])\s*</span>""",
    re.I)


def plaintext_captcha_code(text: str) -> str:
    """Decode ex-load's "plaintext" captcha, exactly as JDownloader does.

    The letters are ordinary HTML spans positioned by CSS.  JDownloader sorts
    them by ``padding-left`` and joins the decoded characters; the form then
    receives the result as ``code``.
    """
    letters: list[tuple[int, str]] = []
    for match in _PLAIN_SPAN_RE.finditer(text or ""):
        try:
            left = int(match.group(1))
        except ValueError:
            continue
        letters.append((left, html_module.unescape(match.group(2))))
    letters.sort(key=lambda item: item[0])
    return "".join(value for _left, value in letters)


def _captcha_kind(form: Form) -> str:
    markup = (form.markup or "").lower()
    if form.has("g-recaptcha-response") or "g-recaptcha" in markup:
        return "reCAPTCHA"
    if form.has("h-captcha-response") or "hcaptcha" in markup:
        return "hCaptcha"
    if form.has("cf-turnstile-response") or "cf-turnstile" in markup:
        return "Cloudflare Turnstile"
    # A plaintext ``code`` field is already filled before this check; only an
    # empty one still needs the user.
    if not form.get("code") and (form.has("code") or "captcha.php" in markup
                                 or "/captcha" in markup):
        return "Captcha"
    return ""


# ------------------------------------------------------------------ wait time
_WAIT_PATTERNS = (
    re.compile(r"""id=["']?countdown_str["']?[^>]*>.*?<span[^>]*>\s*(\d+)\s*</span>""",
               re.I | re.S),
    re.compile(r"""id=["']countdown["'][^>]*>.*?id=["']seconds["'][^>]*>\s*(\d+)\s*<""",
               re.I | re.S),
    re.compile(r"""id=["']seconds["'][^>]*>\s*(\d+)\s*<""", re.I),
    re.compile(r"""class=["'][^"']*seconds[^"']*["'][^>]*>\s*(\d+)\s*<""", re.I),
    re.compile(r"""<span[^>]*id=["'][a-z0-9]+["'][^>]*>\s*(\d+)\s*</span>\s*</div>""",
               re.I),
    re.compile(r"""(?:var|let|const)\s+(?:seconds|wait|countdown|wait_time)\s*=\s*["']?(\d+)""",
               re.I),
    re.compile(r"""\bwait\s+(\d+)\s*(?:second|sec)""", re.I),
)
_WAIT_TEXT_RE = re.compile(r"\bwait\s+(\d+)\s*(?:seconds?|secs?)\b", re.I)


def wait_seconds(text: str) -> int:
    for pattern in _WAIT_PATTERNS:
        match = pattern.search(text or "")
        if match:
            try:
                return max(0, int(match.group(1)))
            except ValueError:
                continue
    # Current ex-load pages wrap the number in tags and line breaks, for
    # example ``Wait <span id="seconds">\n 30\n</span> seconds``.
    match = _WAIT_TEXT_RE.search(_visible_text(text))
    if match:
        try:
            return max(0, int(match.group(1)))
        except ValueError:
            return 0
    return 0


# ------------------------------------------------------------------ direct URL
_DIRECT_PATH_RE = re.compile(
    r"^/(?:files|d|dl|cgi-bin/dl\.cgi)/(?:\d+/)?[A-Za-z0-9]+/.+", re.I)
_DIRECT_URL_RE = re.compile(
    r"""https?://[^\s"'<>]+/(?:files|d|dl|cgi-bin/dl\.cgi)/(?:\d+/)?[A-Za-z0-9]+/[^\s"'<>/]+""",
    re.I)
_HREF_RE = re.compile(
    r"""\b(?:href|data-href|data-url)\s*=\s*["']([^"'<>]+)["']""", re.I)
_JS_LOCATION_RE = re.compile(
    r"""(?:window\.)?location(?:\.href)?\s*=\s*["']([^"']+)["']"""
    r"""|location\.replace\(\s*["']([^"']+)["']\s*\)""",
    re.I)
_META_REFRESH_RE = re.compile(
    r"""<meta[^>]*http-equiv\s*=\s*["']?refresh["']?[^>]*content\s*=\s*["'][^"']*?url\s*=\s*([^"';>]+)""",
    re.I)
_TRAILING = ".,;:)]}\"'"


def _is_xfs_direct(url: str, hoster: Hoster) -> bool:
    """True for the only shapes JDownloader's getDllink() accepts.

    Its regexes require an XFS ``/files``, ``/d``, ``/dl`` or
    ``/cgi-bin/dl.cgi`` path.  An arbitrary ``.rar`` anchor, an image ``src``
    or a favicon is not a download, even when its text says "Download".
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return False
    if hoster.owns(url):
        return False  # another file page, not a file
    return _DIRECT_PATH_RE.match(parts.path or "/") is not None


def _direct_link(page: "_Page", hoster: Hoster) -> str:
    """Find the final URL in a download2 response, as getDllink() does."""
    if page.direct and not hoster.owns(page.direct):
        return page.direct
    text = page.text or ""
    candidates: list[str] = []
    for match in _DIRECT_URL_RE.finditer(text):
        candidates.append(match.group(0).rstrip(_TRAILING))
    for match in _HREF_RE.finditer(text):
        candidates.append(match.group(1).strip())
    for match in _JS_LOCATION_RE.finditer(text):
        value = (match.group(1) or match.group(2) or "").strip()
        if value:
            candidates.append(value)
    seen: set[str] = set()
    for raw in candidates:
        try:
            absolute = urljoin(page.url, html_module.unescape(raw))
        except ValueError:
            continue
        if absolute in seen:
            continue
        seen.add(absolute)
        if _is_xfs_direct(absolute, hoster):
            return absolute
    return ""


def _page_redirect(page: "_Page", hoster: Hoster) -> str:
    """A JavaScript or meta-refresh page hop, as resolveShortURL() follows.

    Only same-host or plugin-owned targets are followed, so an unrelated open
    redirect on a file page cannot pull the resolver off the site.
    """
    text = page.text or ""
    values: list[str] = []
    match = _META_REFRESH_RE.search(text)
    if match:
        values.append(match.group(1))
    for found in _JS_LOCATION_RE.finditer(text):
        value = (found.group(1) or found.group(2) or "").strip()
        if value:
            values.append(value)
    source_host = urlsplit(page.url).hostname or ""
    for raw in values:
        try:
            target = urljoin(page.url, html_module.unescape(raw))
            parts = urlsplit(target)
        except ValueError:
            continue
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            continue
        if target == page.url:
            continue
        if not (_host_owns(parts.hostname, (source_host,))
                or hoster.owns(target)):
            continue
        return target
    return ""


# ------------------------------------------------------------------ HTTP
@dataclass
class _Page:
    url: str
    status: int
    content_type: str
    headers: Any
    text: str = ""
    body: bytes = b""
    direct: str = ""

    def challenge(self, *, allow_generic: bool) -> JobChallenge | None:
        header = classify_headers(self.headers)
        if header is not None:
            return JobChallenge(header.reason, header.provider, self.status,
                                url=self.url)
        if not self.body:
            return None
        found = classify_document(self.body, status=self.status,
                                  content_type=self.content_type)
        if found is None:
            return None
        if found.provider == "Captcha" and not allow_generic:
            # An XFS page with an image captcha is handled on its form; only a
            # page with no form at all is a pure challenge page.
            return None
        return JobChallenge(found.reason, found.provider, self.status,
                            url=self.url)


@dataclass
class _Step:
    """One parsed response: its forms and any direct URL it already holds."""

    page: _Page
    forms: list[Form]
    direct: str = ""


def _content_type(response) -> str:
    return ((response.getheader("Content-Type") or "")
            .split(";")[0].strip().lower())


def _is_download_response(response, status: int) -> bool:
    if status not in (200, 206):
        return False
    ctype = _content_type(response)
    if ("html" in ctype or ctype.startswith("text/")
            or ctype in ("application/json", "application/xml", "text/xml",
                         "application/javascript", "text/javascript")):
        return False
    if response.getheader("Content-Disposition"):
        return True
    try:
        path = urlsplit(response.url).path
    except ValueError:
        return False
    if _DIRECT_PATH_RE.match(path):
        return True
    # A CDN may use an opaque path; a non-HTML body is still the file.
    return bool(ctype)


def _request(url: str, *, headers: dict[str, str] | None = None,
             data: Any = None, timeout: float = 40.0, proxy: str = "",
             cookies: CookieStore | None = None,
             referer: str = "") -> _Page:
    request_headers = dict(headers or {})
    if referer:
        request_headers["Referer"] = referer
    method = "POST" if data is not None else "GET"
    try:
        with http_open(url, headers=request_headers, method=method, data=data,
                       timeout=timeout, proxy=proxy,
                       cookies=cookies) as response:
            status = response.status
            ctype = _content_type(response)
            final = response.url or url
            if _is_download_response(response, status):
                return _Page(final, status, ctype, response.headers, direct=final)
            body = b""
            if status < 400 or "html" in ctype:
                try:
                    body = response.read(BODY_LIMIT)
                except (OSError, HttpError):
                    body = b""
            return _Page(final, status, ctype, response.headers,
                         _decode(body, response.getheader("Content-Type") or ""),
                         body)
    except HttpError as exc:
        raise JobError(str(exc)) from exc


def _submit(form: Form, page: _Page, **kwargs) -> _Page:
    action = urljoin(page.url, form.action or page.url)
    fields = list(form.fields)
    if form.method == "get":
        separator = "&" if urlsplit(action).query else "?"
        return _request(action + separator + urlencode(fields),
                        referer=page.url, **kwargs)
    return _request(action, data=fields, referer=page.url, **kwargs)


def _wait(seconds: float, *, stop, cancelled, paused: Callable[[], bool],
          emit: Callable[..., None] | None, label: str) -> None:
    if seconds <= 0:
        return
    if seconds > WAIT_LIMIT:
        raise JobError(f"{label}: wait time is too long ({int(seconds)} s)")
    if emit is not None:
        try:
            emit("log", level="info",
                 message=f"{label}: waiting {int(seconds)} s for the download")
        except Exception:
            log.debug("wait notice failed", exc_info=True)
    deadline = time.monotonic() + seconds
    while True:
        if cancelled is not None and cancelled.is_set():
            raise JobCancelled("cancelled")
        if stop is not None and stop.is_set():
            raise JobStopped(paused())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))


# ------------------------------------------------------------------ outcomes
@dataclass(frozen=True)
class Resolved:
    """A direct download URL and what the hoster page said about the file."""

    url: str
    name: str = ""
    size: int | None = None
    referer: str = ""


@dataclass(frozen=True)
class HosterInfo:
    """What a grab-time page check can tell the LinkGrabber."""

    name: str = ""
    size: int | None = None
    online: bool | None = None
    comment: str = ""


class _SessionExpired(Exception):
    """The flow must reload the file page for a fresh form and token."""


def _load_page(hoster: Hoster, page: _Page, *, allow_generic: bool,
               direct_first: bool = False,
               captcha_token: str = "") -> _Step:
    """Apply the one set of page rules the whole free flow shares.

    The page is classified once: offline/invalid files, captcha challenges,
    premium-only pages, expired sessions and retry/limit errors all come from
    the same :func:`detect_page` result.  A page returned by a submitted form
    may carry the direct link next to a site-wide price banner: there the link
    wins, as it did before the checks were unified.
    """
    situation = detect_page(page.text, status=page.status, url=page.url)
    if situation.kind in ("offline", "invalid"):
        reason = situation.message or "not found"
        raise JobError(f"{hoster.label}: file is not available ({reason})")
    if page.direct:
        return _Step(page, [], page.direct)
    forms = parse_forms(page.text)
    direct = _direct_link(page, hoster)
    if direct_first and direct:
        return _Step(page, forms, direct)
    challenge = page.challenge(allow_generic=allow_generic and not forms)
    if challenge is not None:
        # A supplied response token lets a challenge widget form proceed to
        # the form step, which puts the token into its real field.  Cookie-only
        # interstitials and widgets without a token field still park the link.
        if not (captcha_token.strip() and forms
                and captcha_response_field(challenge.provider)):
            raise challenge
    if situation.kind == "premium":
        raise JobError(f"{hoster.label}: this file is for premium users only")
    if situation.kind == "expired":
        raise _SessionExpired(situation.message or "expired download session")
    if situation.kind == "captcha_error":
        raise JobChallenge(f"{hoster.label}: wrong captcha", "Captcha",
                           page.status, page.url)
    if situation.kind == "limit":
        raise JobError(f"{hoster.label}: {situation.message or 'download limit reached'}")
    if situation.kind == "error":
        raise JobError(f"{hoster.label}: {situation.message or 'server error'}")
    return _Step(page, forms, direct)


def _fill_password(form: Form, password: str, page: _Page,
                   hoster: Hoster) -> bool:
    """Put the file password on the form, or hand it to the user."""
    field = _password_field(form)
    if not field:
        return False
    if not password:
        raise JobPassword(f"{hoster.label}: file password required",
                          url=page.url)
    form.set(field, password)
    return True


def _wrong_password(text: str) -> bool:
    return _WRONG_PASSWORD_RE.search(text or "") is not None


def inspect_link(hoster: Hoster, url: str, *, headers: dict[str, str] | None = None,
                 timeout: float = 20.0, proxy: str = "",
                 cookies: CookieStore | None = None) -> HosterInfo:
    """Read name, size and availability from the file page (no countdown)."""
    page_url = hoster.content_url(url)
    try:
        page = _request(page_url, headers=headers, timeout=timeout,
                        proxy=proxy, cookies=cookies)
    except JobError as exc:
        return HosterInfo(online=None, comment=f"unreachable: {exc}")
    name, size = page_file_info(page.text)
    forms = parse_forms(page.text)
    challenge = page.challenge(allow_generic=not forms)
    situation = detect_page(page.text, status=page.status, url=page.url)
    if situation.kind in ("offline", "invalid"):
        if situation.kind == "invalid":
            comment = "file not valid"
        elif situation.message in ("file not found", "not found", "no such file",
                                   "HTTP 404", "HTTP 410"):
            comment = "file not found"
        else:
            comment = "file not available"
        return HosterInfo(name=name, size=size, online=False, comment=comment)
    if situation.kind == "premium":
        return HosterInfo(name=name, size=size, online=True,
                          comment="premium only")
    if challenge is not None:
        return HosterInfo(name=name, size=size, online=None,
                          comment=challenge.reason)
    if page.status >= 500:
        return HosterInfo(name=name, size=size, online=None,
                          comment=f"server error (HTTP {page.status})")
    if situation.kind in ("expired", "limit", "error", "captcha_error"):
        return HosterInfo(name=name, size=size, online=None,
                          comment=situation.message)
    comment = ""
    if any(_is_download_form(form) and _password_field(form)
           for form in forms):
        comment = "password protected"
    if not comment:
        bits: list[str] = []
        wait = situation.wait_seconds
        if wait:
            bits.append(f"countdown {wait} s")
        form = _download2_form(forms)
        kind = _captcha_kind(form) if form is not None else ""
        if kind and not (form.has("code") and plaintext_captcha_code(page.text)):
            bits.append(f"{kind} required")
        comment = " · ".join(bits)
    online = bool(name or size or forms or page.status < 400)
    return HosterInfo(name=name, size=size, online=online, comment=comment)


def _resolve_once(hoster: Hoster, url: str, *,
                  headers: dict[str, str] | None = None, timeout: float = 40.0,
                  proxy: str = "", cookies: CookieStore | None = None,
                  password: str = "", captcha_token: str = "",
                  stop=None, cancelled=None,
                  paused: Callable[[], bool] | None = None,
                  emit: Callable[..., None] | None = None) -> Resolved:
    """Run one attempt of the XFS free-download flow."""
    paused = paused or (lambda: False)
    if cookies is None:
        # The page sets a session cookie that the direct URL needs; keep it
        # even when the caller did not bring a jar.
        cookies = CookieStore()
    page_url = hoster.content_url(url)
    name = ""
    size: int | None = None

    def remember(source: _Page) -> None:
        nonlocal name, size
        found_name, found_size = page_file_info(source.text)
        name = name or found_name
        size = size or found_size

    def submit(form: Form, source: _Page) -> tuple[_Page, bool]:
        """Submit a step, filling its password field when it has one."""
        used = _fill_password(form, password, source, hoster)
        result = _submit(form, source, headers=headers, timeout=timeout,
                         proxy=proxy, cookies=cookies)
        return result, used

    def wait(page: _Page) -> None:
        _wait(wait_seconds(page.text), stop=stop, cancelled=cancelled,
              paused=paused, emit=emit, label=hoster.label)

    page = _request(page_url, headers=headers, timeout=timeout,
                    proxy=proxy, cookies=cookies)
    followed: set[str] = set()
    forms: list[Form] = []
    for _hop in range(3):
        remember(page)
        step = _load_page(hoster, page, allow_generic=True,
                          captcha_token=captcha_token)
        if step.direct:
            return Resolved(step.direct, name, size, page.url)
        forms = step.forms
        # Takefile short links can answer with a JavaScript or meta-refresh
        # hop instead of the file page; follow a bounded two-hop chain.
        target = _page_redirect(page, hoster) if not forms else ""
        if not target or target in followed or _hop == 2:
            # Initial page plus at most two redirect hops; every fetched page
            # is parsed above, so the final page always gets its form check.
            break
        followed.add(target)
        page = _request(target, headers=headers, timeout=timeout,
                        proxy=proxy, cookies=cookies)

    form1 = _download1_form(forms)
    if form1 is None:
        # Current ex-load pages start directly with the download2 form.  The
        # old flow had a download1 form first; only reject the page when it
        # has neither free form.
        if _download2_form(forms) is None:
            message = _page_error(page.text)
            situation = detect_page(page.text, status=page.status, url=page.url)
            if (not message and situation.kind not in ("ok", "free", "password")):
                message = situation.message
            raise JobError(f"{hoster.label}: "
                           f"{message or 'no free download form on the page'}")
    else:
        page, password_used = submit(form1, page)
        remember(page)
        step = _load_page(hoster, page, allow_generic=False, direct_first=True,
                          captcha_token=captcha_token)
        if step.direct:
            return Resolved(step.direct, name, size, page.url)
        if password_used and _wrong_password(page.text):
            raise JobPasswordRejected(f"{hoster.label}: wrong password")
        forms = step.forms

        if _download2_form(forms) is None:
            second = _download1_form(forms)
            if second is not None:
                # JDownloader's download1max=1: when step one answers with
                # the step-one form again, wait its countdown and submit it
                # once more.
                wait(page)
                page, second_password = submit(second, page)
                remember(page)
                step = _load_page(hoster, page, allow_generic=False,
                                  direct_first=True,
                                  captcha_token=captcha_token)
                if step.direct:
                    return Resolved(step.direct, name, size, page.url)
                if second_password and _wrong_password(page.text):
                    raise JobPasswordRejected(f"{hoster.label}: wrong password")
                forms = step.forms
                if second_password:
                    leftover = _download1_form(forms)
                    if (leftover is not None and _download2_form(forms) is None
                            and _password_field(leftover)):
                        # The same password step came back without an error
                        # text: treat the repeated form as a rejected password,
                        # not a silent dead-end or an endless pass loop.
                        raise JobPasswordRejected(
                            f"{hoster.label}: wrong password")

    for _attempt in range(DOWNLOAD2_ATTEMPTS):
        form2 = _download2_form(forms)
        if form2 is None:
            message = _page_error(page.text)
            if message:
                raise JobError(f"{hoster.label}: {message}")
            break
        started = time.monotonic()
        password_used = _fill_password(form2, password, page, hoster)
        code = plaintext_captcha_code(page.text)
        if code and form2.has("code"):
            # Ex-load's captcha is in the markup; JDownloader fills it in.
            form2.set("code", code)
        elif form2.has("code") or _PLAIN_MARKER in (page.text or "").lower():
            if not code:
                raise JobChallenge(f"{hoster.label}: captcha required", "Captcha",
                                   page.status, page.url)
        kind = _captcha_kind(form2)
        if kind:
            field = captcha_response_field(kind)
            token = (captcha_token or "").strip()
            if field and token:
                form2.set(field, token)
            else:
                raise JobChallenge(f"{hoster.label}: {kind} required", kind,
                                   page.status, page.url)
        if form2.has("adblock_detected") and not form2.get("adblock_detected"):
            form2.set("adblock_detected", "0")
        elapsed = time.monotonic() - started
        _wait(max(0.0, wait_seconds(page.text) - elapsed), stop=stop,
              cancelled=cancelled, paused=paused, emit=emit,
              label=hoster.label)
        page = _submit(form2, page, headers=headers, timeout=timeout,
                       proxy=proxy, cookies=cookies)
        remember(page)
        step = _load_page(hoster, page, allow_generic=False, direct_first=True,
                          captcha_token=captcha_token)
        if step.direct:
            return Resolved(step.direct, name, size, page.url)
        if password_used and _wrong_password(page.text):
            raise JobPasswordRejected(f"{hoster.label}: wrong password")
        if password_used:
            next_form = _download2_form(step.forms) or _download1_form(step.forms)
            if next_form is not None and _password_field(next_form):
                raise JobPasswordRejected(f"{hoster.label}: wrong password")
        forms = step.forms

    message = _page_error(page.text)
    if not message:
        situation = detect_page(page.text, status=page.status, url=page.url)
        if situation.kind in ("expired", "limit", "error", "captcha_error"):
            message = situation.message
    raise JobError(f"{hoster.label}: "
                   f"{message or 'no download link on the page'}")


def resolve_link(hoster: Hoster, url: str, *,
                 headers: dict[str, str] | None = None, timeout: float = 40.0,
                 proxy: str = "", cookies: CookieStore | None = None,
                 password: str = "", captcha_token: str = "",
                 stop=None, cancelled=None,
                 paused: Callable[[], bool] | None = None,
                 emit: Callable[..., None] | None = None) -> Resolved:
    """Run the XFS free-download flow and return the direct URL.

    ``password`` is the file password from the hand-off queue.  A protected
    page without it raises :class:`JobPassword`; a rejected password fails
    with a clear ``wrong password`` error.  ``captcha_token`` is the solved
    widget response (``h-captcha-response``, ``g-recaptcha-response`` or
    ``cf-turnstile-response``) from the hand-off queue; without it a widget
    page raises :class:`JobChallenge`.  ``stop``/``cancelled`` are the job's
    events; the countdown polls them so a Pause or Stop does not wait for the
    full delay.  ``paused`` reports whether the stop was a pause.  An expired
    download session reloads the file page for a fresh form token up to two
    times.
    """
    paused = paused or (lambda: False)
    if cookies is None:
        cookies = CookieStore()
    reloads = 0
    while True:
        if cancelled is not None and cancelled.is_set():
            raise JobCancelled("cancelled")
        if stop is not None and stop.is_set():
            raise JobStopped(paused())
        try:
            return _resolve_once(
                hoster, url, headers=headers, timeout=timeout, proxy=proxy,
                cookies=cookies, password=password,
                captcha_token=captcha_token, stop=stop,
                cancelled=cancelled, paused=paused, emit=emit)
        except _SessionExpired as exc:
            reloads += 1
            if reloads >= 3:
                raise JobError(
                    f"{hoster.label}: download session expired; reload the "
                    "page and try again") from exc
            log.info("%s: download session expired; reloading the file page",
                     hoster.label)
            if emit is not None:
                try:
                    emit("log", level="info",
                         message=(f"{hoster.label}: download session expired; "
                                  "reloading the page"))
                except Exception:
                    log.debug("session reload notice failed", exc_info=True)


__all__ = [
    "EXLOAD", "Hoster", "HosterInfo", "PageSituation", "Resolved", "TAKEFILE",
    "HOSTERS", "detect_page", "hoster_for", "hoster_named", "inspect_link",
    "is_invalid_file", "is_premium_only", "page_file_info", "parse_forms",
    "plaintext_captcha_code", "resolve_link", "wait_seconds",
]
