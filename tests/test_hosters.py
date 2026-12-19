"""takefile/ex-load resolution: JDownloader's XFileSharingPro free flow."""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

TMP = Path(tempfile.mkdtemp(prefix="jdlite-hoster-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.engine_http import HttpJob  # noqa: E402
from jdlite.engines import (  # noqa: E402
    JobChallenge,
    JobError,
    JobOptions,
    JobPassword,
    JobPasswordRejected,
    JobStopped,
)
from jdlite.extractor import Analyzer  # noqa: E402
from jdlite import hosters as hosters_module  # noqa: E402
from jdlite.hosters import (  # noqa: E402
    EXLOAD,
    TAKEFILE,
    detect_page,
    hoster_for,
    inspect_link,
    is_invalid_file,
    is_premium_only,
    page_file_info,
    parse_forms,
    plaintext_captcha_code,
    resolve_link,
    wait_seconds,
)
from jdlite.manager import CaptchaEntry, DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.plugins import host_label  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.ui.captcha_panel import CaptchaPanel  # noqa: E402

PAYLOAD = b"PAYLOAD!"
PAGE1 = b"""<!doctype html>
<html><head><title>Download sample file.rar</title></head><body>
<h2>Download File <span>sample file.rar</span></h2>
<p>Size: <b>8 B</b></p>
<form method="POST" action="/f/aaaaaaaaaaaa/sample.rar" name="F1">
  <input type="hidden" name="op" value="download1">
  <input type="hidden" name="id" value="aaaaaaaaaaaa">
  <input type="hidden" name="fname" value="sample file.rar">
  <input type="hidden" name="method_premium" value="1">
  <input type="submit" name="method_free" value="Free Download">
</form>
</body></html>"""

PASSWORD_PAGE1 = PAGE1.replace(
    b'<input type="submit" name="method_free" value="Free Download">',
    b'<input type="password" name="password" value="">\n'
    b'  <input type="submit" name="method_free" value="Free Download">',
)

WRONG_PASSWORD_PAGE = b"""<!doctype html>
<html><body>
<div class="error">Wrong password</div>
<form method="POST" action="/f/aaaaaaaaaaaa/sample.rar" name="F1">
  <input type="hidden" name="op" value="download1">
  <input type="hidden" name="id" value="aaaaaaaaaaaa">
  <input type="hidden" name="fname" value="sample file.rar">
  <input type="password" name="password" value="">
  <input type="submit" name="method_free" value="Free Download">
</form>
</body></html>"""

SECOND_STEP = b"""<!doctype html>
<html><body>
<span id="countdown_str">Wait <span id="c">1</span> seconds</span>
<form method="POST" action="/f/aaaaaaaaaaaa/sample.rar" name="F1">
  <input type="hidden" name="op" value="download1">
  <input type="hidden" name="id" value="aaaaaaaaaaaa">
  <input type="hidden" name="fname" value="sample file.rar">
  <input type="submit" name="method_free" value="Free Download">
</form>
</body></html>"""

SECOND_STEP_PASSWORD = SECOND_STEP.replace(
    b'<input type="submit" name="method_free" value="Free Download">',
    b'<input type="password" name="password" value="">\n'
    b'  <input type="submit" name="method_free" value="Free Download">',
)

COUNTDOWN = b"""<!doctype html>
<html><body>
<span id="countdown_str">Wait <span id="c">1</span> seconds</span>
<form method="POST" action="/f/aaaaaaaaaaaa/sample.rar" name="F1">
  <input type="hidden" name="op" value="download2">
  <input type="hidden" name="id" value="aaaaaaaaaaaa">
  <input type="hidden" name="rand" value="r">
  <input type="hidden" name="method_free" value="Free Download">
  <input type="submit" value="Create Download Link">
</form>
</body></html>"""

CAPTCHA_PAGE = b"""<!doctype html>
<html><body>
<span id="countdown_str">Wait <span id="c">1</span> seconds</span>
<form method="POST" action="/f/aaaaaaaaaaaa/sample.rar" name="F1">
  <input type="hidden" name="op" value="download2">
  <input type="hidden" name="id" value="aaaaaaaaaaaa">
  <input type="hidden" name="method_free" value="Free Download">
  <div style="background:#ccc;text-align:center">
    <span style="position:absolute;padding-left:120px;padding-top:4px;">&#66;</span>
    <span style="position:absolute;padding-left:20px;padding-top:4px;">A</span>
    <span style="position:absolute;padding-left:60px;padding-top:4px;">&#49;</span>
    <span style="position:absolute;padding-left:90px;padding-top:4px;">2</span>
    <input type="text" name="code" value="">
  </div>
  <input type="submit" value="Create Download Link">
</form>
</body></html>"""

CHALLENGE_PAGE = b"""<!doctype html>
<html><head><title>Just a moment...</title></head>
<body><script>window._cf_chl_opt={};</script>
<div id="challenge-form"><p>Verify you are human to continue.</p>
<div class="g-recaptcha"></div></div></body></html>"""

OFFLINE_PAGE = b"""<!doctype html>
<html><head><title>Download</title></head><body>
<h1>File Not Found</h1>
<p>The file you were looking for could not be found.</p>
</body></html>"""

RECAPTCHA_PAGE = b"""<!doctype html>
<html><body>
<span id="countdown_str">Wait <span id="c">1</span> seconds</span>
<form method="POST" action="/f/aaaaaaaaaaaa/sample.rar" name="F1">
  <input type="hidden" name="op" value="download2">
  <input type="hidden" name="method_free" value="Free Download">
  <div class="g-recaptcha"></div>
  <input type="hidden" name="g-recaptcha-response" value="">
  <input type="submit" value="Create Download Link">
</form>
</body></html>"""

DECOY_PAGE = b"""<!doctype html>
<html><body>
<img src="/images/logo.png">
<a href="/other/other.rar">Download</a>
<a href="/favicon.ico">favicon</a>
<a href="/dl/token/sample.rar">Download file</a>
</body></html>"""

DECOY_ONLY_PAGE = b"""<!doctype html>
<html><body>
<img src="/images/logo.png">
<a href="/other/other.rar">Download</a>
<a href="/favicon.ico">favicon</a>
</body></html>"""

DIRECT_PRICE_PAGE = b"""<!doctype html>
<html><body>
<div class="price">Get a premium account</div>
<a href="/dl/token/sample.rar">Download file</a>
</body></html>"""

SHORT_PAGE = b"""<!doctype html>
<html><head><script>
window.location.href = '/f/aaaaaaaaaaaa/sample.rar';
</script></head><body>redirecting</body></html>"""


class _Handler(BaseHTTPRequestHandler):
    payload = PAYLOAD
    wait_seconds = 1
    captcha = False
    captcha_kind = ""
    variant = "html"
    challenge = False
    password = ""
    password_error = "Wrong password"
    second_pass = False
    download1_seen = 0
    hits: list[tuple[str, str]] = []
    posts: list[dict[str, str]] = []

    def log_message(self, *args):  # silence test output
        pass

    def _send(self, status: int, body: bytes = b"",
              content_type: str = "text/html; charset=utf-8",
              headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _page(self) -> None:
        page = PASSWORD_PAGE1 if type(self).password else PAGE1
        self._send(200, page, headers={"Set-Cookie": "xfss=ok; Path=/"})

    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path).path
        type(self).hits.append(("GET", path))
        if type(self).challenge:
            self._send(403, CHALLENGE_PAGE)
            return
        if path in ("/f/aaaaaaaaaaaa", "/f/aaaaaaaaaaaa/sample.rar"):
            self._page()
            return
        if path == "/f/aaaaaaaaaaaa/missing.rar":
            self._send(404, OFFLINE_PAGE)
            return
        if path == "/listing":
            self._send(200, b'<html><body>'
                            b'<a href="https://takefile.link/aaaaaaaaaaaa">file</a>'
                            b'<a href="/other.html">other</a>'
                            b"</body></html>")
            return
        if path == "/s/short":
            self._send(200, SHORT_PAGE)
            return
        if path == "/dl/token/sample.rar":
            if ("xfss=ok" not in (self.headers.get("Cookie") or "")
                    or not self.headers.get("Referer")):
                self._send(403, b"forbidden")
                return
            self._send_file(True)
            return
        self._send(404, b"not found")

    def do_HEAD(self):  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/dl/token/sample.rar":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(type(self).payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            return
        self._send(404, b"not found")

    def _send_file(self, body: bool) -> None:
        data = type(self).payload
        header = self.headers.get("Range") or ""
        if header.startswith("bytes="):
            start_text, _, end_text = header[6:].partition("-")
            start = int(start_text or 0)
            end = min(int(end_text) if end_text else len(data) - 1, len(data) - 1)
            chunk = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range",
                             f"bytes {start}-{end}/{len(data)}")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if body:
                self.wfile.write(chunk)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        if body:
            self.wfile.write(data)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        fields = {name: values[-1] for name, values in
                  parse_qs(raw, keep_blank_values=True).items()}
        type(self).posts.append(fields)
        op = fields.get("op", "")
        if op == "download1":
            if (type(self).password
                    and fields.get("password") != type(self).password):
                page = WRONG_PASSWORD_PAGE.replace(
                    b"Wrong password", type(self).password_error.encode())
                self._send(200, page)
                return
            if type(self).second_pass and type(self).download1_seen == 0:
                type(self).download1_seen = 1
                page = (SECOND_STEP_PASSWORD if type(self).password
                        else SECOND_STEP)
                self._send(200, page,
                           headers={"Set-Cookie": "xfss=ok; Path=/"})
                return
            if type(self).variant == "direct-price":
                self._send(200, DIRECT_PRICE_PAGE)
                return
            if type(self).captcha:
                page = CAPTCHA_PAGE
            elif type(self).captcha_kind == "recaptcha":
                page = RECAPTCHA_PAGE
            else:
                page = COUNTDOWN
            self._send(200, page, headers={"Set-Cookie": "xfss=ok; Path=/"})
            return
        if op == "download2":
            if type(self).captcha and fields.get("code") != "A12B":
                self._send(200, b"<div class='error'>Wrong captcha</div>")
                return
            if type(self).variant == "redirect":
                self._send(302, b"", headers={"Location": "/dl/token/sample.rar"})
                return
            if type(self).variant == "decoy":
                self._send(200, DECOY_PAGE)
                return
            if type(self).variant == "decoy-only":
                self._send(200, DECOY_ONLY_PAGE)
                return
            self._send(200, b'<html><body><a href="/dl/token/sample.rar">'
                            b"Download file</a></body></html>")
            return
        self._send(400, b"unknown op")


class XFSHost:
    """A local XFileSharingPro page flow for the tests."""

    def __init__(self, *, wait: int = 1, captcha: bool = False,
                 captcha_kind: str = "", variant: str = "html",
                 challenge: bool = False, password: str = "",
                 password_error: str = "Wrong password",
                 second_pass: bool = False) -> None:
        handler = type("XFSHandler", (_Handler,), {
            "payload": PAYLOAD,
            "wait_seconds": wait,
            "captcha": captcha,
            "captcha_kind": captcha_kind,
            "variant": variant,
            "challenge": challenge,
            "password": password,
            "password_error": password_error,
            "second_pass": second_pass,
            "download1_seen": 0,
            "hits": [],
            "posts": [],
        })
        self.handler = handler
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)

    def __enter__(self) -> "XFSHost":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self.httpd.shutdown()
        self.httpd.server_close()
        return False

    @property
    def base(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}"

    def url(self, path: str) -> str:
        return self.base + path

    @property
    def page(self) -> str:
        return self.url("/f/aaaaaaaaaaaa/sample.rar")

    @property
    def posts(self) -> list[dict[str, str]]:
        return list(self.handler.posts)


def _live_free_page(*, wait: int = 2, rand: str = "rand1",
                    hcaptcha: bool = False, alert: str = "") -> bytes:
    """Current ex-load free page shape: download2 form plus a timer template."""
    captcha = (
        '<script src="https://hcaptcha.com/1/api.js" async defer></script>\n'
        '<div class="h-captcha" data-sitekey="921a0a87-96ee-4e1d-b8b4-dc3f8d5e92f5"></div>'
        if hcaptcha else ""
    )
    alert_html = (f'<div class="alert alert-danger">\n  {alert}\n</div>'
                  if alert else "")
    return f"""<!doctype html>
<html><body>
<h1 class="fw-display fw-bold fs-3 mb-1">sample file.rar</h1>
<span class="small-mono text-secondary">8 B</span>
<span class="badge badge-soft-green rounded-pill px-2">Safe</span>
{alert_html}
<form name="F1" method="POST" action="">
  <input type="hidden" name="op" value="download2">
  <input type="hidden" name="id" value="aaaaaaaaaaaa">
  <input type="hidden" name="rand" value="{rand}">
  <input type="hidden" name="referer" value="">
  <input type="hidden" name="method_free" value="">
  <input type="hidden" name="method_premium" value="">
  <div class="row g-3" id="dl-choice">
    <button type="button" id="free-dl-trigger" class="btn btn-panel">Free Download</button>
  </div>
  <template id="dl-actual-template">
    <button id="downloadbtn" class="btn btn-primary download-btn downloadbtn">
      <div class="large fw-600">Create download link</div>
      <div id="countdown" class="row align-items-center g-3" data-status="disabled">
        <div class="large fw-600 countdown">
          Wait <span id="seconds">
              {wait}
            </span>
            seconds
        </div>
      </div>
    </button>
    <div class="mt-3">
      {captcha}
    </div>
  </template>
  <div id="dl-actual"></div>
</form>
</body></html>""".encode()


LIVE_PREMIUM_PAGE = b"""<!doctype html>
<html><body>
<h1 class="fw-display fw-bold fs-3 mb-1">premium file.rar</h1>
<span class="small-mono text-secondary">126.1 MB</span>
<span class="badge badge-soft-amber rounded-pill px-2">
  <i class="bi bi-star-fill me-1"></i>Premium Only</span>
<div id="premium-msg" class="mt-4 mb-4 p-3 rounded-3">
  <div class="fw-semibold">This file is available for
    <span style="color:var(--amber);">Premium Users only</span>.</div>
</div>
<a href="https://ex-load.com/premium/" class="btn btn-grad">Become a Premium User now</a>
</body></html>"""

LIVE_INVALID_PAGE = b"""<!doctype html>
<html><body>
<div class="glass p-4 p-lg-5 text-center">
  <h1 class="fw-display fw-bold fs-4 mt-3 mb-2">Error</h1>
  <div class="text-secondary">File not valid</div>
</div>
</body></html>"""


class LiveExLoadHandler(BaseHTTPRequestHandler):
    """Current ex-load download2-only flow with a server-side timer check."""

    payload = PAYLOAD
    wait_seconds = 2
    hcaptcha = False
    premium = False
    invalid = False
    expire_first_post = False
    force_skipped = False
    page_alert = ""
    rand_seq = 0
    rand_times: dict[str, float] = {}
    gets = 0
    posts: list[dict[str, str]] = []
    expired_once_done = False
    hits: list[tuple[str, str]] = []

    def log_message(self, *args):  # silence test output
        pass

    def _send(self, status: int, body: bytes = b"",
              content_type: str = "text/html; charset=utf-8",
              headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    @classmethod
    def _issue_rand(cls) -> str:
        cls.rand_seq += 1
        rand = f"rand{cls.rand_seq}"
        cls.rand_times[rand] = time.monotonic()
        return rand

    def _page(self) -> None:
        cls = type(self)
        cls.gets += 1
        if cls.premium:
            body = LIVE_PREMIUM_PAGE
        elif cls.invalid:
            body = LIVE_INVALID_PAGE
        else:
            body = _live_free_page(wait=cls.wait_seconds, rand=cls._issue_rand(),
                                   hcaptcha=cls.hcaptcha, alert=cls.page_alert)
        self._send(200, body, headers={"Set-Cookie": "xfss=ok; Path=/"})

    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path).path
        type(self).hits.append(("GET", path))
        if path in ("/f/aaaaaaaaaaaa", "/f/aaaaaaaaaaaa/sample.rar"):
            self._page()
            return
        if path.startswith("/premium"):
            self._send(200, LIVE_PREMIUM_PAGE)
            return
        if path == "/dl/token/sample.rar":
            self._send(200, type(self).payload,
                       content_type="application/octet-stream")
            return
        self._send(404, b"not found")

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        fields = {name: values[-1] for name, values in
                  parse_qs(raw, keep_blank_values=True).items()}
        cls = type(self)
        cls.posts.append(fields)
        if fields.get("op") != "download2":
            self._send(400, b"unknown op")
            return
        if cls.force_skipped:
            self._send(200, _live_free_page(
                wait=cls.wait_seconds, rand=cls._issue_rand(),
                hcaptcha=cls.hcaptcha, alert="Skipped countdown"))
            return
        issued = cls.rand_times.get(fields.get("rand", ""))
        if issued is None:
            self._send(200, _live_free_page(
                wait=cls.wait_seconds, rand=cls._issue_rand(),
                hcaptcha=cls.hcaptcha, alert="Expired download session"))
            return
        if time.monotonic() - issued < cls.wait_seconds - 0.1:
            self._send(200, _live_free_page(
                wait=cls.wait_seconds, rand=cls._issue_rand(),
                hcaptcha=cls.hcaptcha, alert="Skipped countdown"))
            return
        if cls.hcaptcha and not fields.get("h-captcha-response"):
            self._send(302, b"", headers={"Location": "/premium/"})
            return
        if cls.expire_first_post and not cls.expired_once_done:
            cls.expired_once_done = True
            self._send(200, _live_free_page(
                wait=cls.wait_seconds, rand=cls._issue_rand(),
                hcaptcha=cls.hcaptcha, alert="Expired download session"))
            return
        self._send(200, b'<html><body><a href="/dl/token/sample.rar">'
                        b"Download file</a></body></html>")


class LiveExLoadHost:
    """A local copy of the current ex-load page flow."""

    def __init__(self, *, wait: int = 2, hcaptcha: bool = False,
                 premium: bool = False, invalid: bool = False,
                 expire_first_post: bool = False,
                 force_skipped: bool = False, page_alert: str = "") -> None:
        handler = type("LiveHandler", (LiveExLoadHandler,), {
            "payload": PAYLOAD,
            "wait_seconds": wait,
            "hcaptcha": hcaptcha,
            "premium": premium,
            "invalid": invalid,
            "expire_first_post": expire_first_post,
            "force_skipped": force_skipped,
            "page_alert": page_alert,
            "rand_seq": 0,
            "rand_times": {},
            "gets": 0,
            "posts": [],
            "expired_once_done": False,
            "hits": [],
        })
        self.handler = handler
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)

    def __enter__(self) -> "LiveExLoadHost":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self.httpd.shutdown()
        self.httpd.server_close()
        return False

    @property
    def base(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}"

    def url(self, path: str) -> str:
        return self.base + path

    @property
    def page(self) -> str:
        return self.url("/f/aaaaaaaaaaaa/sample.rar")

    @property
    def posts(self) -> list[dict[str, str]]:
        return list(self.handler.posts)


class RegistryTest(unittest.TestCase):
    def test_takefile_domains_and_url_shapes(self):
        urls = (
            "https://takefile.link/aaaaaaaaaaaa/sample.rar",
            "https://www.takefile.link/aaaaaaaaaaaa",
            "https://vip.takefile.link/aaaaaaaaaaaa",
            "https://filecheck.link/aaaaaaaaaaaa/sample.rar",
            "https://takefile.link/d/aaaaaaaaaaaa",
            "https://takefile.link/e/aaaaaaaaaaaa",
            "https://takefile.link/embed-aaaaaaaaaaaa.html",
        )
        for url in urls:
            with self.subTest(url=url):
                self.assertIs(hoster_for(url), TAKEFILE)
        self.assertIsNone(hoster_for("https://takefile.link/upgrade"))
        self.assertIsNone(hoster_for("https://takefile.link/user_login"))
        self.assertIsNone(hoster_for("https://not-takefile.link/aaaaaaaaaaaa"))
        self.assertIsNone(hoster_for("https://example.com/aaaaaaaaaaaa"))

    def test_exload_special_link_becomes_a_normal_page(self):
        self.assertIs(hoster_for(
            "https://ex-load.com/dl?op=download1&id=aaaaaaaaaaaa"), EXLOAD)
        self.assertIs(hoster_for("https://ex-load.com/aaaaaaaaaaaa/file.rar"),
                      EXLOAD)
        self.assertEqual(
            EXLOAD.content_url(
                "https://www.ex-load.com/dl?op=download1&id=aaaaaaaaaaaa"),
            "https://ex-load.com/aaaaaaaaaaaa")
        self.assertIsNone(hoster_for("https://ex-load.com/dl?op=download2&id=x"))

    def test_embed_and_short_urls_open_the_normal_page(self):
        self.assertEqual(
            TAKEFILE.content_url(
                "https://takefile.link/embed-aaaaaaaaaaaa.html"),
            "https://takefile.link/aaaaaaaaaaaa")
        self.assertEqual(
            TAKEFILE.content_url("https://takefile.link/e/aaaaaaaaaaaa"),
            "https://takefile.link/d/aaaaaaaaaaaa")
        self.assertEqual(
            TAKEFILE.content_url("http://www.takefile.link/aaaaaaaaaaaa/x.rar"),
            "http://takefile.link/aaaaaaaaaaaa/x.rar")

    def test_display_names(self):
        self.assertEqual(host_label("https://vip.takefile.link/a"), "Takefile")
        self.assertEqual(host_label("https://filecheck.link/a"), "Takefile")
        self.assertEqual(host_label("https://ex-load.com/a"), "Ex-Load")


class PageParsingTest(unittest.TestCase):
    def test_name_and_size_from_the_file_page(self):
        name, size = page_file_info(PAGE1.decode())
        self.assertEqual(name, "sample file.rar")
        self.assertEqual(size, len(PAYLOAD))

    def test_offline_page_has_no_file_info(self):
        self.assertEqual(page_file_info(OFFLINE_PAGE.decode()), ("", None))

    def test_plaintext_captcha_letters_are_sorted_by_position(self):
        self.assertEqual(plaintext_captcha_code(CAPTCHA_PAGE.decode()), "A12B")
        self.assertEqual(plaintext_captcha_code("<html><body>no code</body></html>"),
                         "")

    def test_countdown_shapes(self):
        self.assertEqual(wait_seconds(COUNTDOWN.decode()), 1)
        self.assertEqual(
            wait_seconds('<span class="seconds" id="x"> 30 </span>'), 30)
        self.assertEqual(
            wait_seconds('<span id="abc123">45</span></div>'), 45)
        self.assertEqual(wait_seconds("<html>nothing</html>"), 0)

    def test_forms_keep_the_download_fields(self):
        forms = parse_forms(COUNTDOWN.decode())
        self.assertEqual(len(forms), 1)
        self.assertEqual(forms[0].get("op"), "download2")
        self.assertEqual(forms[0].get("method_free"), "Free Download")

    def test_download2_selector_ignores_a_download1_form(self):
        forms = parse_forms(
            '<form name="F1"><input type="hidden" name="op" value="download1">'
            '<input type="hidden" name="method_free" value="Free Download"></form>'
            '<form name="F2"><input type="hidden" name="op" value="download2">'
            '</form>')
        chosen = hosters_module._download2_form(forms)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.get("op"), "download2")


class LivePageDetectionTest(unittest.TestCase):
    def test_live_page_name_size_and_timer_are_read(self):
        page = _live_free_page(wait=30, rand="abc")
        self.assertEqual(page_file_info(page.decode()),
                         ("sample file.rar", len(PAYLOAD)))
        self.assertEqual(wait_seconds(page.decode()), 30)
        self.assertEqual(detect_page(page.decode(), url="https://ex-load.com/abc"),
                         hosters_module.PageSituation(
                             "countdown", "30 s countdown", 30))

    def test_premium_only_message_across_markup_is_detected(self):
        self.assertTrue(is_premium_only(LIVE_PREMIUM_PAGE.decode()))
        self.assertFalse(is_premium_only(_live_free_page().decode()))
        self.assertEqual(
            page_file_info(LIVE_PREMIUM_PAGE.decode()),
            ("premium file.rar", int(126.1 * 1024 ** 2)))
        situation = detect_page(
            LIVE_PREMIUM_PAGE.decode(), url="https://ex-load.com/premium-file")
        self.assertEqual(situation.kind, "premium")
        self.assertEqual(situation.message, "premium only")

    def test_invalid_file_and_error_cards_are_detected(self):
        self.assertTrue(is_invalid_file(LIVE_INVALID_PAGE.decode()))
        situation = detect_page(
            LIVE_INVALID_PAGE.decode(), url="https://ex-load.com/bad")
        self.assertEqual(situation.kind, "invalid")
        self.assertEqual(situation.message, "file not valid")
        no_file = (
            "<html><body><h1>Error</h1>"
            "<div class=\"text-secondary\">No such file</div></body></html>")
        self.assertEqual(detect_page(no_file).kind, "offline")
        self.assertEqual(detect_page(no_file).message, "no such file")

    def test_session_limit_and_server_errors_are_detected(self):
        expired = detect_page(_live_free_page(
            alert="Expired download session").decode())
        self.assertEqual((expired.kind, expired.message),
                         ("expired", "expired download session"))
        skipped = detect_page(_live_free_page(
            alert="Skipped countdown").decode())
        self.assertEqual((skipped.kind, skipped.message),
                         ("error", "countdown skipped"))
        limit = detect_page(
            "<div class='alert alert-danger'>You have to wait 24 hours "
            "between downloads</div>")
        self.assertEqual(limit.kind, "limit")
        self.assertIn("24 hours", limit.message)
        error = detect_page(
            "<div class='alert alert-danger'>Error happened when generating "
            "Download Link</div>")
        self.assertEqual((error.kind, error.message),
                         ("error", "download link generation failed"))

    def test_inspect_link_reports_live_premium_invalid_and_timer_states(self):
        with LiveExLoadHost(premium=True) as server:
            info = inspect_link(EXLOAD, server.page, timeout=5)
            self.assertIs(info.online, True)
            self.assertEqual(info.comment, "premium only")
            self.assertEqual(info.name, "premium file.rar")
        with LiveExLoadHost(invalid=True) as server:
            info = inspect_link(EXLOAD, server.page, timeout=5)
            self.assertIs(info.online, False)
            self.assertEqual(info.comment, "file not valid")
        with LiveExLoadHost(wait=2, hcaptcha=True) as server:
            info = inspect_link(EXLOAD, server.page, timeout=5)
            self.assertIs(info.online, True)
            self.assertEqual(info.comment, "countdown 2 s · hCaptcha required")
        for alert, expected in (
                ("Expired download session", "expired download session"),
                ("You have to wait 24 hours between downloads",
                 "You have to wait 24 hours")):
            with self.subTest(alert=alert), \
                    LiveExLoadHost(wait=0, page_alert=alert) as server:
                info = inspect_link(EXLOAD, server.page, timeout=5)
                self.assertIsNone(info.online,
                                  "a 200 error page must not look online")
                self.assertIn(expected, info.comment)


class LiveExLoadFlowTest(unittest.TestCase):
    def test_download2_only_page_waits_then_resolves(self):
        with LiveExLoadHost(wait=1) as server:
            started = time.monotonic()
            resolved = resolve_link(EXLOAD, server.page, timeout=5)
            self.assertGreaterEqual(time.monotonic() - started, 0.9)
            self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))
            self.assertEqual(resolved.name, "sample file.rar")
            self.assertEqual(resolved.size, len(PAYLOAD))
            self.assertEqual([post.get("op") for post in server.posts],
                             ["download2"])

    def test_hcaptcha_page_opens_the_hand_off_without_posting(self):
        with LiveExLoadHost(wait=1, hcaptcha=True) as server:
            with self.assertRaises(JobChallenge) as caught:
                resolve_link(EXLOAD, server.page, timeout=5)
            self.assertEqual(caught.exception.provider, "hCaptcha")
            self.assertEqual(server.posts, [],
                             "the download2 form must not be submitted without a captcha token")

    def test_hcaptcha_token_is_posted_and_resolves(self):
        with LiveExLoadHost(wait=0, hcaptcha=True) as server:
            resolved = resolve_link(EXLOAD, server.page, timeout=5,
                                    captcha_token="hcaptcha-token-123")
            self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))
            self.assertEqual(len(server.posts), 1)
            self.assertEqual(server.posts[0].get("h-captcha-response"),
                             "hcaptcha-token-123")

    def test_premium_and_invalid_pages_fail_with_clear_errors(self):
        with LiveExLoadHost(premium=True) as server:
            with self.assertRaises(JobError) as caught:
                resolve_link(EXLOAD, server.page, timeout=5)
            self.assertIn("premium users only", str(caught.exception).lower())
        with LiveExLoadHost(invalid=True) as server:
            with self.assertRaises(JobError) as caught:
                resolve_link(EXLOAD, server.page, timeout=5)
            self.assertIn("file not valid", str(caught.exception).lower())

    def test_expired_session_reloads_the_page_and_succeeds(self):
        events: list[tuple[str, dict]] = []

        def emit(kind: str, **payload) -> None:
            events.append((kind, payload))

        with LiveExLoadHost(wait=0, expire_first_post=True) as server:
            resolved = resolve_link(EXLOAD, server.page, timeout=5,
                                    emit=emit)
            self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))
            self.assertEqual(server.handler.gets, 2)
            self.assertEqual([post.get("op") for post in server.posts],
                             ["download2", "download2"])
            logs = [payload.get("message", "") for kind, payload in events
                    if kind == "log"]
            self.assertTrue(any("reloading" in message for message in logs),
                            logs)

    def test_skipped_countdown_is_reported_not_looped(self):
        with LiveExLoadHost(wait=0, force_skipped=True) as server:
            with self.assertRaises(JobError) as caught:
                resolve_link(EXLOAD, server.page, timeout=5)
            self.assertIn("countdown skipped", str(caught.exception).lower())
            self.assertEqual(len(server.posts), 1)


class XFSFlowTest(unittest.TestCase):
    def test_takefile_free_flow_and_download(self):
        with tempfile.TemporaryDirectory() as tmp, XFSHost() as server:
            resolved = resolve_link(TAKEFILE, server.page, timeout=5)
            self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))
            self.assertEqual(resolved.name, "sample file.rar")
            self.assertEqual(resolved.size, len(PAYLOAD))
            self.assertEqual([post.get("op") for post in server.posts],
                             ["download1", "download2"])
            self.assertEqual(server.posts[0].get("method_free"), "Free Download")
            self.assertNotIn("method_premium", server.posts[0])

            dest = Path(tmp) / "sample file.rar"
            job = HttpJob(server.page, JobOptions(
                dest=dest, chunks=1, retries=0, timeout=5,
                hoster="takefile"), known_name="sample file.rar")
            events: list[tuple] = []
            job._emit_cb = lambda kind, **payload: events.append((kind, payload))
            result = job.run()
            self.assertEqual(Path(result.path).read_bytes(), PAYLOAD)
            self.assertTrue(any(kind == "log" for kind, _payload in events))

    def test_exload_plaintext_captcha_is_filled_and_accepted(self):
        with XFSHost(captcha=True) as server:
            resolved = resolve_link(EXLOAD, server.page, timeout=5)
            self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))
            self.assertEqual(server.posts[1].get("code"), "A12B")

    def test_direct_url_from_a_redirect(self):
        with XFSHost(variant="redirect") as server:
            resolved = resolve_link(TAKEFILE, server.page, timeout=5)
            self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))

    def test_offline_file_is_reported_at_grab_and_start(self):
        with XFSHost() as server:
            url = server.url("/f/aaaaaaaaaaaa/missing.rar")
            info = inspect_link(TAKEFILE, url, timeout=5)
            self.assertIs(info.online, False)
            self.assertEqual(info.comment, "file not found")
            with self.assertRaises(JobError) as caught:
                resolve_link(TAKEFILE, url, timeout=5)
            self.assertIn("not available", str(caught.exception).lower())

    def test_unrelated_links_never_become_the_download(self):
        with XFSHost(variant="decoy") as server:
            resolved = resolve_link(TAKEFILE, server.page, timeout=5)
            self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))

    def test_decoy_only_page_fails_instead_of_saving_a_wrong_file(self):
        with XFSHost(variant="decoy-only") as server:
            with self.assertRaises(JobError):
                resolve_link(TAKEFILE, server.page, timeout=5)

    def test_form_level_captcha_raises_the_hand_off(self):
        with XFSHost(captcha_kind="recaptcha") as server:
            with self.assertRaises(JobChallenge) as caught:
                resolve_link(TAKEFILE, server.page, timeout=5)
            self.assertEqual(caught.exception.provider, "reCAPTCHA")

    def test_short_page_javascript_redirect_is_followed(self):
        with XFSHost() as server:
            resolved = resolve_link(TAKEFILE, server.url("/s/short"), timeout=5)
            self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))

    def test_countdown_stop_does_not_wait_it_out(self):
        stop = threading.Event()
        timer = threading.Timer(0.4, stop.set)
        timer.start()
        try:
            with XFSHost(wait=30) as server:
                started = time.monotonic()
                with self.assertRaises(JobStopped):
                    resolve_link(TAKEFILE, server.page, timeout=5, stop=stop)
                self.assertLess(time.monotonic() - started, 5)
        finally:
            timer.cancel()

    def test_password_page_prompts_then_resolves_with_the_password(self):
        for hoster in (TAKEFILE, EXLOAD):
            with self.subTest(hoster=hoster.label), \
                    XFSHost(password="secret") as server:
                info = inspect_link(hoster, server.page, timeout=5)
                self.assertIs(info.online, True)
                self.assertEqual(info.comment, "password protected")
                with self.assertRaises(JobPassword) as caught:
                    resolve_link(hoster, server.page, timeout=5)
                self.assertIn("password", caught.exception.reason.lower())
                self.assertEqual(server.posts, [],
                                 "the download form ran without the password")
                resolved = resolve_link(hoster, server.page, timeout=5,
                                        password="secret")
                self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))

    def test_wrong_password_is_a_clear_error(self):
        for hoster in (TAKEFILE, EXLOAD):
            for wording in ("Wrong password", "The password is not correct"):
                with self.subTest(hoster=hoster.label, wording=wording), \
                        XFSHost(password="secret",
                                password_error=wording) as server:
                    with self.assertRaises(JobPasswordRejected) as caught:
                        resolve_link(hoster, server.page, timeout=5,
                                     password="bad")
                    self.assertNotIsInstance(caught.exception, JobPassword)
                    self.assertIn("wrong password", str(caught.exception).lower())

    def test_direct_link_wins_over_a_price_banner_after_submit(self):
        for hoster in (TAKEFILE, EXLOAD):
            with self.subTest(hoster=hoster.label), \
                    XFSHost(variant="direct-price") as server:
                resolved = resolve_link(hoster, server.page, timeout=5)
                self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))

    def test_second_download1_pass_reaches_the_direct_url(self):
        for hoster in (TAKEFILE, EXLOAD):
            with self.subTest(hoster=hoster.label), \
                    XFSHost(second_pass=True) as server:
                resolved = resolve_link(hoster, server.page, timeout=5)
                self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))
                self.assertEqual([post.get("op") for post in server.posts],
                                 ["download1", "download1", "download2"])

    def test_password_survives_the_second_download1_pass(self):
        for hoster in (TAKEFILE, EXLOAD):
            with self.subTest(hoster=hoster.label), \
                    XFSHost(password="secret", second_pass=True) as server:
                resolved = resolve_link(hoster, server.page, timeout=5,
                                        password="secret")
                self.assertEqual(resolved.url, server.url("/dl/token/sample.rar"))
                self.assertEqual([post.get("op") for post in server.posts],
                                 ["download1", "download1", "download2"])
                self.assertEqual([post.get("password")
                                  for post in server.posts[:2]],
                                 ["secret", "secret"])


class ResolvedHeaderTest(unittest.TestCase):
    def _resolved_headers(self, direct_url: str) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            headers = {
                "Authorization": "Basic secret",
                "X-Rule-Key": "rule-secret",
                "User-Agent": "JDLite test",
                "Referer": "https://takefile.example/file/abc",
            }
            options = JobOptions(dest=Path(tmp) / "file.bin", hoster="takefile",
                                 headers=headers)
            job = HttpJob("https://takefile.example/file/abc", options)
            resolved = hosters_module.Resolved(
                url=direct_url,
                referer="https://takefile.example/file/abc")
            with mock.patch("jdlite.engine_http.resolve_link",
                            return_value=resolved):
                job._resolve_hoster()
            self.assertEqual(job.url, direct_url)
            return options.headers

    def test_cross_origin_direct_url_drops_origin_headers(self):
        headers = self._resolved_headers(
            "https://cdn.other.example/direct/file.bin")
        self.assertNotIn("Authorization", headers)
        self.assertNotIn("X-Rule-Key", headers)
        self.assertEqual(headers.get("User-Agent"), "JDLite test")
        self.assertEqual(headers.get("Referer"),
                         "https://takefile.example/file/abc")

    def test_same_origin_direct_url_keeps_authorization(self):
        headers = self._resolved_headers(
            "https://takefile.example/direct/file.bin")
        self.assertEqual(headers.get("Authorization"), "Basic secret")
        self.assertEqual(headers.get("X-Rule-Key"), "rule-secret")


class AnalyzerTest(unittest.TestCase):
    def test_root_link_is_a_hoster_link_not_a_page_crawl(self):
        events: list[tuple[str, dict]] = []
        lock = threading.Lock()

        def emit(kind: str, **payload) -> None:
            with lock:
                events.append((kind, payload))

        with tempfile.TemporaryDirectory() as tmp, XFSHost() as server:
            settings = Settings(download_dir=tmp)
            accounts = AccountStore(Path(tmp) / "accounts.json")
            analyzer = Analyzer(settings, accounts, emit)
            with mock.patch("jdlite.extractor.hoster_for", return_value=TAKEFILE):
                analyzer.run([server.page])
            links = [payload["candidate"] for kind, payload in events
                     if kind == "link"]
            packages = [payload for kind, payload in events if kind == "package"]
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0].name, "sample file.rar")
            self.assertEqual(links[0].size, len(PAYLOAD))
            self.assertEqual(links[0].availability, "online")
            self.assertEqual(links[0].meta.get("hoster"), "takefile")
            self.assertEqual(packages[0]["name"], "sample file.rar")
            self.assertFalse(any("No downloadable links" in str(payload)
                                 for _kind, payload in events))

    def test_extensionless_hoster_link_survives_a_page_crawl(self):
        with tempfile.TemporaryDirectory() as tmp, XFSHost() as server:
            analyzer = Analyzer(Settings(download_dir=tmp),
                                AccountStore(Path(tmp) / "accounts.json"),
                                lambda *args, **kwargs: None)
            _title, links, _probe, _embeds, _explicit = analyzer._crawl(
                server.url("/listing"))
            self.assertIn("https://takefile.link/aaaaaaaaaaaa", links)
            self.assertNotIn(server.url("/other.html"), links)


class ScriptAnalyzerTest(unittest.TestCase):
    def test_linkcrawler_exload_script_routes_match_to_the_hoster(self):
        events: list[tuple[str, dict]] = []
        lock = threading.Lock()

        def emit(kind: str, **payload) -> None:
            with lock:
                events.append((kind, payload))

        with tempfile.TemporaryDirectory() as tmp, LiveExLoadHost(wait=0) as server:
            settings = Settings(download_dir=tmp)
            settings.crawler_rules = [{
                "enabled": True, "name": "Ex-Load test script",
                "pattern": r"^http://127\.0\.0\.1:\d+/f/aaaaaaaaaaaa",
                "script": "exload",
            }]
            accounts = AccountStore(Path(tmp) / "accounts.json")
            analyzer = Analyzer(settings, accounts, emit)
            with mock.patch("jdlite.extractor.hoster_for", return_value=None):
                analyzer.run([server.page])
            links = [payload["candidate"] for kind, payload in events
                     if kind == "link"]
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0].name, "sample file.rar")
            self.assertEqual(links[0].meta.get("hoster"), "exload")
            self.assertEqual(links[0].comment, "")


class ManagerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @contextmanager
    def _manager(self, tmp: str):
        config = Path(tmp) / "config"
        config.mkdir(parents=True, exist_ok=True)
        settings = Settings(download_dir=str(Path(tmp) / "downloads"))
        settings.tray_enabled = False
        settings.clipboard_monitor = False
        with mock.patch("jdlite.manager.config_dir", return_value=config):
            manager = DownloadManager(
                settings, AccountStore(Path(tmp) / "accounts.json"),
                StatsTracker())
            try:
                yield manager
            finally:
                manager.shutdown()

    def _wait(self, manager: DownloadManager, predicate, *, label: str,
              timeout: float = 20.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.app.processEvents()
            manager.tick()
            if predicate():
                return
            time.sleep(0.02)
        state = [(link.name, link.state, link.error)
                 for _package, link in manager.iter_links()]
        self.fail(f"timed out waiting for {label}: {state}")

    def test_manager_resolves_and_downloads_with_one_connection(self):
        with tempfile.TemporaryDirectory() as tmp, XFSHost() as server, \
                self._manager(tmp) as manager:
            package = manager.add_package("Takefile")
            link = manager.add_link(
                package, url=server.page, name="sample file.rar",
                engine="http", meta={"hoster": "takefile"})
            self.assertIsNotNone(link)
            manager.start_all()
            manager._schedule()  # start now, before the job can finish
            job = manager._jobs.get(link.uid)
            self.assertIsNotNone(job)
            self.assertEqual(job.options.hoster, "takefile")
            self.assertEqual(job.options.chunks, 1,
                             "XFS free downloads use one connection")
            self._wait(manager, lambda: link.state == State.FINISHED,
                       label="the resolved download")
            self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
            self.assertEqual(len(server.posts), 2)

    def test_captcha_token_hand_off_resumes_and_stays_in_memory(self):
        with tempfile.TemporaryDirectory() as tmp, \
                LiveExLoadHost(wait=0, hcaptcha=True) as server, \
                self._manager(tmp) as manager:
            package = manager.add_package("TokenHandoff")
            link = manager.add_link(
                package, url=server.page, name="sample file.rar",
                engine="http", meta={"hoster": "exload"})
            self.assertIsNotNone(link)
            manager.start_all()
            self._wait(manager, lambda: link.state == State.CHALLENGE,
                       label="the hCaptcha hand-off")
            queue = manager.captcha_queue()
            self.assertEqual(len(queue), 1)
            self.assertEqual(queue[0].provider, "hCaptcha")
            self.assertEqual(server.posts, [],
                             "the download2 form ran before a token arrived")
            self.assertTrue(manager.resume_challenge(
                link.uid, "h-captcha-response="))
            error = manager.resume_challenge(
                link.uid, "h-captcha-response=solved-token-123")
            self.assertEqual(error, "")
            self._wait(manager, lambda: link.state == State.FINISHED,
                       label="the token download")
            self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
            self.assertEqual(server.posts[-1].get("h-captcha-response"),
                             "solved-token-123")
            self.assertNotIn(link.uid, manager._link_captcha_tokens,
                             "the token outlived the download")
            stored = manager._store_path().read_text(encoding="utf-8")
            self.assertNotIn("solved-token-123", stored,
                             "a captcha token reached downloads.json")

    def test_captcha_challenge_uses_the_browser_hand_off(self):
        with tempfile.TemporaryDirectory() as tmp, \
                XFSHost(challenge=True) as server, self._manager(tmp) as manager:
            package = manager.add_package("Challenge")
            link = manager.add_link(package, url=server.page,
                                    name="sample file.rar", engine="http",
                                    meta={"hoster": "takefile"})
            manager.start_all()
            self._wait(manager, lambda: link.state == State.CHALLENGE,
                       label="the challenge")
            queue = manager.captcha_queue()
            self.assertEqual(len(queue), 1)
            self.assertEqual(queue[0].provider, "Cloudflare")
            self.assertEqual(queue[0].url, server.page)

    def test_password_hand_off_resumes_and_downloads(self):
        for key in ("takefile", "exload"):
            with self.subTest(hoster=key):
                with tempfile.TemporaryDirectory() as tmp, \
                        XFSHost(password="secret") as server, \
                        self._manager(tmp) as manager:
                    package = manager.add_package("Password")
                    link = manager.add_link(
                        package, url=server.page, name="sample file.rar",
                        engine="http", meta={"hoster": key})
                    self.assertIsNotNone(link)
                    manager.start_all()
                    self._wait(manager, lambda: link.state == State.CHALLENGE,
                               label="the password prompt")
                    queue = manager.captcha_queue()
                    self.assertEqual(len(queue), 1)
                    self.assertEqual(queue[0].kind, "password")
                    self.assertEqual(queue[0].provider, "Password")
                    self.assertEqual(server.posts, [],
                                     "the job posted before the password")
                    error = manager.resume_challenge(link.uid, "session=x")
                    self.assertIn("file password", error.lower())
                    self.assertEqual(manager.resume_password(link.uid, "secret"), "")
                    self._wait(manager, lambda: link.state == State.FINISHED,
                               label="the password download")
                    self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
                    self.assertTrue(any(post.get("password") == "secret"
                                        for post in server.posts))
                    self.assertNotIn(link.uid, manager._link_passwords,
                                     "the password outlived the download")
                    stored = manager._store_path().read_text(encoding="utf-8")
                    self.assertNotIn("secret", stored,
                                     "a file password reached downloads.json")

    def test_wrong_password_fails_without_a_silent_retry(self):
        for key in ("takefile", "exload"):
            with self.subTest(hoster=key):
                with tempfile.TemporaryDirectory() as tmp, \
                        XFSHost(password="secret",
                                password_error="The password is not correct") \
                        as server, self._manager(tmp) as manager:
                    package = manager.add_package("WrongPassword")
                    link = manager.add_link(
                        package, url=server.page, name="sample file.rar",
                        engine="http", meta={"hoster": key})
                    manager.start_all()
                    self._wait(manager, lambda: link.state == State.CHALLENGE,
                               label="the password prompt")
                    self.assertEqual(manager.resume_password(link.uid, "bad"), "")
                    self._wait(manager, lambda: link.state == State.FAILED,
                               label="the wrong-password failure")
                    self.assertIn("wrong password", link.error.lower())
                    self.assertEqual(manager.captcha_queue(), [])
                    self.assertNotIn(link.uid, manager._link_passwords)
                    self.assertEqual([post.get("op") for post in server.posts],
                                     ["download1"],
                                     "a rejected password was retried silently")

    def test_second_download1_pass_downloads_through_the_manager(self):
        for key in ("takefile", "exload"):
            with self.subTest(hoster=key):
                with tempfile.TemporaryDirectory() as tmp, \
                        XFSHost(second_pass=True) as server, \
                        self._manager(tmp) as manager:
                    package = manager.add_package("SecondPass")
                    link = manager.add_link(
                        package, url=server.page, name="sample file.rar",
                        engine="http", meta={"hoster": key})
                    manager.start_all()
                    self._wait(manager, lambda: link.state == State.FINISHED,
                               label="the second-pass download")
                    self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
                    self.assertEqual([post.get("op") for post in server.posts],
                                     ["download1", "download1", "download2"])


class HandoffPanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_password_entry_shows_its_own_prompt(self):
        panel = CaptchaPanel({"negative": "#ff0000", "positive": "#00ff00"})
        try:
            panel.set_challenges([CaptchaEntry(
                uid="u1", name="file.rar",
                url="https://takefile.link/aaaaaaaaaaaa",
                reason="Takefile: file password required",
                provider="Password", detected=time.time(), kind="password")])
            panel.show()
            self.app.processEvents()
            self.assertTrue(panel.password_row.isVisible())
            self.assertTrue(panel.session.isHidden())
            self.assertTrue(panel.token_row.isHidden())
            self.assertTrue(panel.resume_button.isHidden())
            sent: list[tuple[str, str]] = []
            panel.passwordRequested.connect(
                lambda uid, value: sent.append((uid, value)))
            panel.password_edit.setText("secret")
            panel.password_button.click()
            self.assertEqual(sent, [("u1", "secret")])

            panel.set_challenges([])
            self.app.processEvents()
            self.assertTrue(panel.password_row.isHidden())
            self.assertTrue(panel.session.isVisible())
        finally:
            panel.hide()
            panel.deleteLater()
            self.app.processEvents()

    def test_captcha_token_field_emits_token_with_or_without_cookies(self):
        panel = CaptchaPanel({"negative": "#ff0000", "positive": "#00ff00"})
        try:
            panel.set_challenges([CaptchaEntry(
                uid="u1", name="file.rar", url="https://ex-load.com/abc",
                reason="Ex-Load: hCaptcha required", provider="hCaptcha",
                detected=time.time())])
            panel.show()
            self.app.processEvents()
            self.assertTrue(panel.token_row.isVisible())
            self.assertIn("h-captcha-response", panel.token_edit.placeholderText())
            sent: list[tuple[str, str]] = []
            panel.resumeRequested.connect(
                lambda uid, value: sent.append((uid, value)))
            panel.token_edit.setText("token-1")
            panel.resume_button.click()
            self.assertEqual(sent[-1], ("u1", "h-captcha-response=token-1"))
            panel.session.setPlainText("session=passed")
            panel.token_edit.setText("token-2")
            panel.resume_button.click()
            self.assertEqual(sent[-1],
                             ("u1", "session=passed\nh-captcha-response=token-2"))
            panel.set_challenges([CaptchaEntry(
                uid="u2", name="other.rar", url="https://example.com/a",
                reason="Cloudflare browser check", provider="Cloudflare",
                detected=time.time())])
            self.app.processEvents()
            self.assertTrue(panel.token_row.isHidden())
            self.assertEqual(panel.token_edit.text(), "")
        finally:
            panel.hide()
            panel.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
