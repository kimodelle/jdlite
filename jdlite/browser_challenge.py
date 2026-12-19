"""Embedded browser hand-off for hCaptcha challenges.

The ex-load file page hides its hCaptcha widget in a ``<template>`` that is
cloned into the page after the Free Download button is clicked.  A real browser
session must tick the checkbox (and solve any follow-up challenge); the widget
then writes a one-use token into the ``h-captcha-response`` textarea.  This
module supplies a small Qt WebEngine dialog that lets the user do that inside
JDLite, collects the token and the site's session cookies, and returns the
same hand-off text that the paste box accepts.

The pure helpers (cookie scoping, Netscape formatting, token extraction
helpers) use only the standard library so they can be tested without Qt
WebEngine.  Qt WebEngine is imported only when the dialog is created, after
``prepare_webengine_environment`` has located the resource files.  When the
engine is unavailable the window falls back to the system browser and the
existing paste/token prompt.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PyQt6.QtCore import QCoreApplication, QTimer, QUrl, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .captcha import CAPTCHA_RESPONSE_FIELDS, captcha_response_field

log = logging.getLogger(__name__)

#: Minimum length of a value accepted from a widget response field.
MIN_CAPTCHA_TOKEN = 8

#: JavaScript run once after the page loads.  Current ex-load pages render the
#: real download button and hCaptcha widget only after #free-dl-trigger is
#: clicked; older pages already contain the widget and are left untouched.
TRIGGER_FREE_DOWNLOAD_JS = """(() => {
  const trigger = document.getElementById('free-dl-trigger');
  const rendered = document.querySelector(
    '.h-captcha, .g-recaptcha, .cf-turnstile, ' +
    '[name="h-captcha-response"], [name="g-recaptcha-response"], ' +
    '[name="cf-turnstile-response"]');
  if (trigger && !rendered) {
    trigger.click();
    return 'triggered';
  }
  return 'ready';
})()"""

#: Read the widget response fields without touching browser-internal APIs.
PROBE_TOKEN_JS = """(() => {
  const fields = [
    ['hCaptcha', 'h-captcha-response'],
    ['reCAPTCHA', 'g-recaptcha-response'],
    ['Cloudflare Turnstile', 'cf-turnstile-response']
  ];
  for (const [provider, name] of fields) {
    const el = document.querySelector('[name="' + name + '"]');
    if (!el) continue;
    const value = String(el.value || '').trim();
    if (value.length >= 8) {
      return {provider: provider, token: value, href: String(location.href)};
    }
  }
  return {provider: '', token: '', href: String(location.href)};
})()"""


# --------------------------------------------------------------------- helpers
def webengine_resource_dirs() -> tuple[Path | None, Path | None]:
    """Find the Qt WebEngine resource and locale folders on this system.

    PyQt6 and PyQt6-WebEngine can be split between the distribution packages
    and the user site (``pip install --user``).  The Qt6 data folder belongs
    to whichever PyQt6 wheel/package has it, so search every entry on
    ``sys.path`` rather than only the imported ``PyQt6`` file.
    """
    candidates: list[Path] = []
    try:
        spec = importlib.util.find_spec("PyQt6")
    except Exception:
        spec = None
    if spec is not None:
        for location in list(spec.submodule_search_locations or []):
            candidates.append(Path(location))
    for raw in sys.path:
        if not raw:
            continue
        try:
            candidates.append(Path(raw) / "PyQt6")
        except (OSError, ValueError):
            continue
    seen: set[str] = set()
    resources: Path | None = None
    locales: Path | None = None
    for package in candidates:
        key = str(package)
        if key in seen:
            continue
        seen.add(key)
        base = package / "Qt6"
        if resources is None:
            found = base / "resources"
            if (found / "icudtl.dat").is_file():
                resources = found
        if locales is None:
            found = base / "translations" / "qtwebengine_locales"
            if found.is_dir():
                locales = found
        if resources is not None and locales is not None:
            break
    return resources, locales


def parse_webengine_proxy(proxy: str | None) -> tuple[str, str, str] | None:
    """Translate JDLite's proxy setting for Chromium WebEngine.

    Returns ``(server_url, username, password)`` or ``None`` when no proxy is
    configured.  ``server_url`` has no credentials so they never appear in a
    Chromium process command line; the dialog supplies them through the page's
    proxy authentication signal instead.  The accepted forms match the HTTP
    engine: an optional ``http://`` or ``https://`` scheme, an optional
    username and password, and port 8080 when no port is given.
    """
    raw = str(proxy or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parts = urlsplit(raw)
        port = parts.port
        host = parts.hostname
    except ValueError as exc:
        raise ValueError(f"invalid proxy: {exc}") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported proxy scheme: {scheme or '(none)'}")
    if not host:
        raise ValueError("invalid proxy: no host")
    if port is None:
        port = 8080
    host_for_url = f"[{host}]" if ":" in host else host
    server = f"{scheme}://{host_for_url}:{port}"
    username = unquote(parts.username) if parts.username is not None else ""
    password = unquote(parts.password) if parts.password is not None else ""
    return server, username, password


def _split_chromium_flags(flags: str) -> list[tuple[str, str]]:
    """Split Chromium flags on shell quotes and spaces.

    Returns ``(decoded_token, original_text)`` pairs.  Keeping the original
    text lets a replacement preserve quoted values and their inner spacing.
    """
    items: list[tuple[str, str]] = []
    text = str(flags or "")
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        start = index
        decoded: list[str] = []
        quote = ""
        while index < length:
            char = text[index]
            if quote:
                if char == quote:
                    quote = ""
                elif char == "\\" and quote == '"' and index + 1 < length:
                    index += 1
                    decoded.append(text[index])
                else:
                    decoded.append(char)
            elif char in "\"'":
                quote = char
            elif char == "\\" and index + 1 < length:
                index += 1
                decoded.append(text[index])
            elif char.isspace():
                break
            else:
                decoded.append(char)
            index += 1
        items.append(("".join(decoded), text[start:index]))
    return items


def _replace_chromium_flag(flags: str, name: str, value: str) -> str:
    """Replace one Chromium switch without rewriting quoted flags."""
    items = _split_chromium_flags(flags)
    kept: list[str] = []
    index = 0
    while index < len(items):
        token, raw = items[index]
        if token == name:
            index += 1
            # A bare switch consumes its value as the following token.
            if index < len(items) and not items[index][0].startswith("-"):
                index += 1
            continue
        if token.startswith(name + "="):
            index += 1
            continue
        kept.append(raw)
        index += 1
    kept.append(f"{name}={value}")
    return " ".join(kept)


def _chromium_flag_value(flags: str, name: str) -> str:
    """Return the value of the last occurrence of a Chromium switch."""
    items = _split_chromium_flags(flags)
    value = ""
    index = 0
    prefix = name + "="
    while index < len(items):
        token = items[index][0]
        if token == name:
            if index + 1 < len(items) and not items[index + 1][0].startswith("-"):
                value = items[index + 1][0]
                index += 2
                continue
        elif token.startswith(prefix):
            value = token[len(prefix):]
        index += 1
    return value


def _merge_proxy_bypass(existing: str) -> str:
    """Add Chromium's loopback-bypass opt-out to a bypass list."""
    rules = [rule for rule in str(existing or "").split(";") if rule]
    if "<-loopback>" not in rules:
        rules.append("<-loopback>")
    return ";".join(rules)


def prepare_webengine_environment(proxy: str | None = None) -> None:
    """Set the environment Qt WebEngine needs before its first import.

    Existing caller values win.  Offscreen/minimal test or headless runs also
    need software rendering; a normal desktop keeps its GPU acceleration.
    When *proxy* is set, Chromium uses it for page, iframe and redirect
    requests instead of its system proxy settings.  Chromium reads this
    switch before the first WebEngine page is created, so a changed proxy
    needs an application restart to reach the embedded browser.
    """
    proxy_info = (parse_webengine_proxy(proxy)
                  if proxy is not None else None)
    resources, locales = webengine_resource_dirs()
    if resources is not None and not os.environ.get("QTWEBENGINE_RESOURCES_PATH"):
        os.environ["QTWEBENGINE_RESOURCES_PATH"] = str(resources)
    if locales is not None and not os.environ.get("QTWEBENGINE_LOCALES_PATH"):
        os.environ["QTWEBENGINE_LOCALES_PATH"] = str(locales)
    platform = (os.environ.get("QT_QPA_PLATFORM") or "").strip().lower()
    if platform in ("offscreen", "minimal"):
        flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
        if "--disable-gpu" not in flags.split():
            os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (
                f"{flags} --disable-gpu".strip()
            )
    if proxy_info is not None:
        flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
        bypass = _merge_proxy_bypass(
            _chromium_flag_value(flags, "--proxy-bypass-list"))
        flags = _replace_chromium_flag(
            flags, "--proxy-server", proxy_info[0])
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = _replace_chromium_flag(
            flags, "--proxy-bypass-list", bypass)
    try:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")
    except OSError:
        pass


def webengine_status(proxy: str | None = None) -> tuple[bool, str]:
    """Return ``(available, reason)`` for the embedded browser engine.

    Importing Qt WebEngine initialises its Chromium libraries; call this only
    from a process that already owns a QApplication (the GUI or a test).
    *proxy* is JDLite's proxy setting; a bad value reports the engine as
    unavailable instead of letting Chromium silently connect directly.
    """
    try:
        prepare_webengine_environment(proxy)
    except ValueError as exc:
        return False, str(exc)
    application = QCoreApplication.instance()
    if application is None:
        return False, "QApplication is not running"
    # Qt WebEngine aborts in its Chromium command-line setup when the
    # application was created with an empty argv list.  Treat that as an
    # unavailable engine so the hand-off can fall back instead of crashing.
    if not QCoreApplication.arguments():
        return False, "QApplication was created without a program name"
    try:
        from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile  # noqa: F401
        from PyQt6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
    except Exception as exc:  # missing wheel, missing shared library, ...
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def _as_text(value) -> str:
    """Turn a QByteArray/bytes/str cookie field into text."""
    if value is None:
        return ""
    if hasattr(value, "data"):
        try:
            value = value.data()
        except Exception:
            pass
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def _safe_field(value) -> bool:
    """Cookie fields must not break the tab-separated Netscape line."""
    text = _as_text(value)
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def cookie_entry_from_network(cookie, *, now: float | None = None) -> dict | None:
    """Convert a QNetworkCookie-like value into a portable cookie entry.

    Accepts either a QNetworkCookie or a mapping with the same field names, so
    the conversion can be tested without Qt WebEngine.  Returns ``None`` for
    malformed or already-expired cookies.
    """
    now = time.time() if now is None else float(now)
    try:
        if isinstance(cookie, dict):
            name = _as_text(cookie.get("name"))
            value = _as_text(cookie.get("value"))
            raw_domain = _as_text(cookie.get("domain"))
            path = _as_text(cookie.get("path")) or "/"
            secure = bool(cookie.get("secure"))
            expires = cookie.get("expires") or cookie.get("expiration") or 0
        else:
            name = _as_text(cookie.name())
            value = _as_text(cookie.value())
            raw_domain = _as_text(cookie.domain())
            path = _as_text(cookie.path()) or "/"
            secure = bool(cookie.isSecure())
            expiration = cookie.expirationDate()
            expires = (expiration.toSecsSinceEpoch()
                       if expiration is not None and expiration.isValid() else 0)
    except Exception:
        return None
    name = name.strip()
    raw_domain = raw_domain.strip().lower()
    if not name or not raw_domain:
        return None
    if not all(_safe_field(part) for part in (name, raw_domain, path)):
        return None
    if not _safe_field(value):
        return None
    try:
        expires_at = float(expires or 0)
    except (TypeError, ValueError):
        expires_at = 0.0
    if expires_at and expires_at <= now:
        return None
    domain = raw_domain.lstrip(".")
    if not domain:
        return None
    path = path if path.startswith("/") else "/"
    return {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "secure": secure,
        # Qt keeps a leading dot for domain cookies; host-only cookies have no
        # leading dot.  Our mapping form uses the same convention.
        "host_only": not raw_domain.startswith("."),
        "expires": expires_at,
    }


def _domain_matches(host: str, domain: str, host_only: bool) -> bool:
    host = (host or "").lower().rstrip(".")
    domain = (domain or "").lower().lstrip(".").rstrip(".")
    if not host or not domain:
        return False
    if host_only:
        return host == domain
    return host == domain or host.endswith("." + domain)


def scoped_cookie_entries(entries, url: str) -> list[dict]:
    """Keep cookie entries that apply to *url*'s host and are still valid."""
    parts = urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    if not host:
        return []
    now = time.time()
    merged: dict[tuple[str, str, str], dict] = {}
    for item in entries or []:
        if not isinstance(item, dict):
            continue
        try:
            entry = cookie_entry_from_network(item, now=now)
        except Exception:
            entry = None
        if entry is None:
            continue
        if not _domain_matches(host, entry["domain"], entry["host_only"]):
            continue
        key = (entry["domain"], entry["path"], entry["name"])
        merged[key] = entry
    return list(merged.values())


def format_netscape_cookies(entries, url: str) -> list[str]:
    """Render scoped cookies as Netscape cookies.txt lines (no header)."""
    lines: list[str] = []
    for entry in scoped_cookie_entries(entries, url):
        domain = entry["domain"]
        include = "FALSE" if entry["host_only"] else "TRUE"
        display_domain = domain if entry["host_only"] else "." + domain
        expires = int(entry["expires"]) if entry["expires"] > 0 else 0
        lines.append("\t".join((
            display_domain,
            include,
            entry["path"],
            "TRUE" if entry["secure"] else "FALSE",
            str(expires),
            entry["name"],
            entry["value"],
        )))
    return lines


def build_handoff_text(provider: str, token: str, entries, url: str) -> str:
    """Build the hand-off text consumed by ``parse_challenge_input``.

    The result contains only cookies scoped to the challenged URL plus one
    widget token line, for example
    ``h-captcha-response=<token>``.  No token or cookie is logged or saved to
    ``downloads.json`` by this module.
    """
    token = str(token or "").strip()
    if not token:
        raise ValueError("empty captcha token")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise ValueError("captcha token contains a control character")
    field_name = (captcha_response_field(provider)
                  or CAPTCHA_RESPONSE_FIELDS.get("hCaptcha", "h-captcha-response"))
    cookie_lines = format_netscape_cookies(entries, url)
    lines: list[str] = []
    if cookie_lines:
        lines.append("# Netscape HTTP Cookie File")
        lines.extend(cookie_lines)
    lines.append(f"{field_name}={token}")
    return "\n".join(lines)


# --------------------------------------------------------------------- dialog
class BrowserChallengeDialog(QDialog):
    """A real Chromium page that lets the user tick hCaptcha inside JDLite.

    On a token, the dialog emits ``captured(uid, handoff_text)`` once.  No
    automatic checkbox ticking or CAPTCHA solving happens here: the user ticks
    the box (and solves any challenge shown), and JDLite only observes the
    response field and its own profile's cookies.
    """

    captured = pyqtSignal(str, str)
    fallbackRequested = pyqtSignal(str)

    def __init__(self, uid: str, url: str, *, user_agent: str = "",
                 proxy: str = "", parent: QWidget | None = None,
                 poll_interval_ms: int = 400) -> None:
        super().__init__(parent)
        self.uid = str(uid)
        self.url = str(url)
        self._poll_interval_ms = max(50, int(poll_interval_ms))
        self._trigger_retry_seconds = max(
            0.8, self._poll_interval_ms * 4 / 1000.0)
        self._trigger_ready = False
        self._next_trigger_at = 0.0
        proxy_info = parse_webengine_proxy(proxy) if proxy else None
        prepare_webengine_environment(proxy if proxy else None)
        self._proxy_username = proxy_info[1] if proxy_info else ""
        self._proxy_password = proxy_info[2] if proxy_info else ""
        from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
        from PyQt6.QtWebEngineWidgets import QWebEngineView

        self.setWindowTitle("hCaptcha hand-off — JDLite")
        self.setModal(False)
        self.resize(1080, 820)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)
        self.info_label = QLabel(
            "Tick the hCaptcha checkbox in the page below. JDLite captures "
            "the h-captcha-response token and the site cookies, then resumes "
            "the download automatically. If an hCaptcha picture challenge "
            "opens, solve it in the page."
        )
        self.info_label.setWordWrap(True)
        root.addWidget(self.info_label)
        self.status_label = QLabel("Loading the challenge page…")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        # An off-the-record profile keeps the challenge session isolated and
        # avoids writing browser cookies to disk.
        self.profile = QWebEngineProfile(self)
        try:
            self.profile.setPersistentCookiesPolicy(
                QWebEngineProfile.PersistentCookiesPolicy.NoPersistentCookies)
        except Exception:
            pass
        if user_agent:
            self.profile.setHttpUserAgent(user_agent)
        self.page = QWebEnginePage(self.profile, self)
        if self._proxy_username or self._proxy_password:
            self.page.proxyAuthenticationRequired.connect(self._on_proxy_auth)
        self.view = QWebEngineView(self)
        self.view.setPage(self.page)
        root.addWidget(self.view, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.reload_button = QPushButton("Reload page")
        self.reload_button.setObjectName("browser-challenge-reload")
        self.reload_button.clicked.connect(self.reload)
        buttons.addWidget(self.reload_button)
        self.fallback_button = QPushButton("Open in system browser")
        self.fallback_button.setObjectName("browser-challenge-fallback")
        self.fallback_button.clicked.connect(self._fallback)
        buttons.addWidget(self.fallback_button)
        buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("browser-challenge-cancel")
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        root.addLayout(buttons)

        self._cookies: dict[tuple[str, str, str], dict] = {}
        self._done = False
        self._pending: tuple[str, str] | None = None
        self._released = False
        self._store = self.profile.cookieStore()
        self._store.cookieAdded.connect(self._on_cookie_added)
        self._store.cookieRemoved.connect(self._on_cookie_removed)
        self.page.loadProgress.connect(self._on_load_progress)
        self.page.loadFinished.connect(self._on_load_finished)

        self._timer = QTimer(self)
        self._timer.setInterval(self._poll_interval_ms)
        self._timer.timeout.connect(self._poll)
        self._capture_timer = QTimer(self)
        self._capture_timer.setSingleShot(True)
        self._capture_timer.timeout.connect(self._complete_capture)
        self.finished.connect(self._on_finished)
        self.page.setUrl(QUrl(self.url))

    # ------------------------------------------------------------------ page
    def _on_proxy_auth(self, _request_url, authenticator, _proxy_host) -> None:
        if self._released:
            return
        if not (self._proxy_username or self._proxy_password):
            return
        try:
            authenticator.setUser(self._proxy_username)
            authenticator.setPassword(self._proxy_password)
        except Exception:
            log.debug("could not supply proxy credentials", exc_info=True)

    def _on_load_progress(self, progress: int) -> None:
        if not self._done:
            self.status_label.setText(f"Loading the challenge page… {progress}%")

    def _on_load_finished(self, ok: bool) -> None:
        if self._done:
            return
        if not ok:
            self._timer.stop()
            self.status_label.setText(
                "The embedded browser could not load the challenge page. "
                "Use “Open in system browser” to solve it there."
            )
            return
        self.status_label.setText(
            "Page loaded. Waiting for the hCaptcha checkbox…")
        self._timer.start()
        # Current ex-load pages need one click on Free Download to clone the
        # real download button and hCaptcha widget into the live DOM.  The
        # page scripts can arrive after loadFinished (slow proxy or CDN), so
        # polling retries the click until the cloned widget exists.
        self._trigger_ready = False
        self._next_trigger_at = time.monotonic() + self._trigger_retry_seconds
        self.page.runJavaScript(TRIGGER_FREE_DOWNLOAD_JS, self._on_triggered)

    def _on_triggered(self, result) -> None:
        if self._done or self._released:
            return
        if result == "ready":
            self._trigger_ready = True
            self.status_label.setText(
                "Tick the hCaptcha checkbox in the page above.")
        elif result == "triggered":
            self.status_label.setText(
                "Free Download opened — tick the hCaptcha checkbox in the page "
                "above.")
        # A missing/None result (navigation or script error) keeps retries on.

    def _poll(self) -> None:
        if self._done or self._released or self._pending is not None:
            return
        now = time.monotonic()
        if not self._trigger_ready and now >= self._next_trigger_at:
            self._next_trigger_at = now + self._trigger_retry_seconds
            self.page.runJavaScript(TRIGGER_FREE_DOWNLOAD_JS, self._on_triggered)
        self.page.runJavaScript(PROBE_TOKEN_JS, self._on_probe)

    def _on_probe(self, result) -> None:
        if (self._done or self._released or self._pending is not None
                or not isinstance(result, dict)):
            return
        token = str(result.get("token") or "").strip()
        if len(token) < MIN_CAPTCHA_TOKEN:
            return
        provider = str(result.get("provider") or "hCaptcha")
        self._pending = (provider, token)
        # The cookieAdded signal for a document.cookie write may still be in
        # the event queue.  A short owned timer lets it arrive before building
        # the hand-off text; rejecting the dialog cancels this timer.
        self._capture_timer.start(120)

    def _complete_capture(self) -> None:
        if self._released or self._done or self._pending is None:
            return
        provider, token = self._pending
        self._done = True
        self._timer.stop()
        try:
            text = build_handoff_text(
                provider, token, list(self._cookies.values()), self.url)
        except ValueError as exc:
            log.warning("captured captcha token was rejected: %s", exc)
            self._pending = None
            if not self._released:
                self._done = False
                self._timer.start()
            self.status_label.setText(
                "The captcha response could not be read. Reload and try again.")
            return
        count = len(scoped_cookie_entries(list(self._cookies.values()), self.url))
        self.status_label.setText(
            f"Captured the {provider} token and {count} cookie(s). "
            "Resuming the download…")
        self.captured.emit(self.uid, text)

    # ------------------------------------------------------------------ cookies
    def _on_cookie_added(self, cookie) -> None:
        entry = cookie_entry_from_network(cookie)
        if entry is None:
            return
        key = (entry["domain"], entry["path"], entry["name"])
        self._cookies[key] = entry

    def _on_cookie_removed(self, cookie) -> None:
        try:
            raw_domain = _as_text(cookie.domain()).strip().lower()
            name = _as_text(cookie.name()).strip()
            path = _as_text(cookie.path()) or "/"
        except Exception:
            return
        self._cookies.pop((raw_domain.lstrip("."), path, name), None)

    # ------------------------------------------------------------------ actions
    def reload(self) -> None:
        if self._released:
            return
        self._done = False
        self._pending = None
        self._trigger_ready = False
        self._capture_timer.stop()
        self._timer.stop()
        self.status_label.setText("Reloading the challenge page…")
        self.page.setUrl(QUrl(self.url))

    def _fallback(self) -> None:
        self.fallbackRequested.emit(self.uid)
        self.reject()

    def _release_page(self) -> None:
        """Delete the page before its profile to avoid Chromium teardown crashes."""
        if self._released:
            return
        self._released = True
        # Block any callback already in the event queue and cancel a pending
        # capture debounce; closing the dialog must never resume a download.
        self._done = True
        self._pending = None
        self._timer.stop()
        try:
            self._capture_timer.stop()
        except RuntimeError:
            pass
        try:
            self._store.cookieAdded.disconnect(self._on_cookie_added)
            self._store.cookieRemoved.disconnect(self._on_cookie_removed)
        except Exception:
            pass
        try:
            self.page.loadProgress.disconnect(self._on_load_progress)
            self.page.loadFinished.disconnect(self._on_load_finished)
        except Exception:
            pass
        try:
            self.page.deleteLater()
        except RuntimeError:
            pass
        try:
            self.view.deleteLater()
        except RuntimeError:
            pass
        try:
            self.profile.deleteLater()
        except RuntimeError:
            pass

    def done(self, result: int) -> None:
        self._release_page()
        super().done(result)

    def _on_finished(self, _result: int) -> None:
        self._timer.stop()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._release_page()
        super().closeEvent(event)


__all__ = [
    "BrowserChallengeDialog",
    "MIN_CAPTCHA_TOKEN",
    "PROBE_TOKEN_JS",
    "TRIGGER_FREE_DOWNLOAD_JS",
    "build_handoff_text",
    "cookie_entry_from_network",
    "format_netscape_cookies",
    "parse_webengine_proxy",
    "prepare_webengine_environment",
    "scoped_cookie_entries",
    "webengine_resource_dirs",
    "webengine_status",
]
