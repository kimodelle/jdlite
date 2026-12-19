"""Embedded WebEngine hCaptcha hand-off and ex-load no-solver flow tests.

The local server models the current ex-load page: a template is cloned by the
Free Download button, a checkbox writes the h-captcha-response token, and the
form POST is rejected as "Wrong captcha" unless it carries both that token and
a cookie that only the browser session received (set by page JavaScript).
"""
from __future__ import annotations

import base64
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

_TMP = Path(tempfile.mkdtemp(prefix="jdlite-browser-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QCoreApplication, QEvent, Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from jdlite import browser_challenge  # noqa: E402
from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.browser_challenge import (  # noqa: E402
    BrowserChallengeDialog,
    build_handoff_text,
    cookie_entry_from_network,
    format_netscape_cookies,
    parse_webengine_proxy,
    prepare_webengine_environment,
    scoped_cookie_entries,
    webengine_status,
)
from jdlite.captcha import parse_challenge_input  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.grabber import LinkGrabber  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.scheduler import Scheduler, ScheduleStore  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.mainwindow import MainWindow  # noqa: E402

prepare_webengine_environment()
try:
    from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile  # noqa: F401,E402
    from PyQt6.QtWebEngineWidgets import QWebEngineView  # noqa: F401,E402
    _WEBENGINE_IMPORT_ERROR: str = ""
except Exception as _exc:  # missing wheel/shared library: skip only browser tests
    _WEBENGINE_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

# Qt WebEngine needs a non-empty argv and shared OpenGL contexts before the
# QApplication exists.  Unit test modules share one QApplication, so create it
# here (at import time, before any test runs) with a program name.
QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
_TEST_APP = QApplication.instance()
if _TEST_APP is None:
    _TEST_APP = QApplication(["jdlite-browser-tests"])

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = b"PAYLOAD!"
TOKEN = "browser-token-1234567890"
BROWSER_COOKIE = "browser_js_cookie=from-browser"

_BROWSER_PAGE = """<!doctype html>
<html><body>
<h1 class="fw-display fw-bold fs-3 mb-1">sample file.rar</h1>
<span class="small-mono text-secondary">8 B</span>
<form name="F1" method="POST" action="">
  <input type="hidden" name="op" value="download2">
  <input type="hidden" name="id" value="aaaaaaaaaaaa">
  <input type="hidden" name="rand" value="__RAND__">
  <input type="hidden" name="referer" value="">
  <input type="hidden" name="method_free" value="">
  <input type="hidden" name="method_premium" value="">
  <div class="row g-3" id="dl-choice">
    <button type="button" id="free-dl-trigger" class="btn btn-panel">Free Download</button>
  </div>
  <template id="dl-actual-template">
    <button id="downloadbtn" type="submit" class="btn btn-primary download-btn" disabled>
      <div class="large fw-600">Create download link</div>
      <div id="countdown" class="row align-items-center g-3" data-status="disabled">
        <div class="large fw-600 countdown">
          Wait <span id="seconds">__WAIT__</span> seconds
        </div>
      </div>
    </button>
    <div class="mt-3">
      <div class="h-captcha">
        <label><input type="checkbox" id="mock-captcha-check"> I am human</label>
        <textarea name="h-captcha-response" class="hidden" style="display:none"></textarea>
      </div>
    </div>
  </template>
  <div id="dl-actual"></div>
</form>
<script>
function attachFreeDownloadTrigger() {
  document.getElementById('free-dl-trigger').addEventListener('click', function () {
    var holder = document.getElementById('dl-actual');
    if (holder.childElementCount) return;
    var node = document.getElementById('dl-actual-template').content.cloneNode(true);
    holder.appendChild(node);
  });
}
if (__DELAY__ > 0) {
  setTimeout(attachFreeDownloadTrigger, __DELAY__);
} else {
  attachFreeDownloadTrigger();
}
document.addEventListener('change', function (event) {
  var target = event.target;
  if (target && target.id === 'mock-captcha-check' && target.checked) {
    var field = document.querySelector('[name="h-captcha-response"]');
    if (field) field.value = '__TOKEN__';
    var button = document.getElementById('downloadbtn');
    if (button) button.disabled = false;
  }
});
document.cookie = 'browser_js_cookie=from-browser; path=/; SameSite=Lax';
</script>
</body></html>"""


class BrowserExLoadHandler(BaseHTTPRequestHandler):
    """Local ex-load-shaped page with a browser-only cookie and token check."""

    payload = PAYLOAD
    wait_seconds = 1
    trigger_delay_ms = 0
    posts: list[tuple[dict[str, str], str]] = []
    rand_seq = 0
    rand_times: dict[str, float] = {}

    def log_message(self, *args):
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

    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path).path
        if path in ("/f/aaaaaaaaaaaa", "/f/aaaaaaaaaaaa/sample.rar"):
            cls = type(self)
            page = (_BROWSER_PAGE
                    .replace("__RAND__", cls._issue_rand())
                    .replace("__WAIT__", str(cls.wait_seconds))
                    .replace("__TOKEN__", TOKEN)
                    .replace("__DELAY__", str(cls.trigger_delay_ms)))
            self._send(200, page.encode("utf-8"),
                       headers={"Set-Cookie": "xfss=browser-session; Path=/; HttpOnly"})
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
        cookie_header = self.headers.get("Cookie") or ""
        cls.posts.append((fields, cookie_header))
        if fields.get("op") != "download2":
            self._send(400, b"unknown op")
            return
        issued = cls.rand_times.get(fields.get("rand", ""))
        if issued is None:
            self._send(200, b"<div class='alert alert-danger'>Expired download session</div>")
            return
        if time.monotonic() - issued < cls.wait_seconds - 0.1:
            self._send(200, b"<div class='alert alert-danger'>Skipped countdown</div>")
            return
        if (fields.get("h-captcha-response") != TOKEN
                or BROWSER_COOKIE not in cookie_header):
            self._send(200, b"<div class='error'>Wrong captcha</div>")
            return
        self._send(200, b'<html><body><a href="/dl/token/sample.rar">'
                        b"Download file</a></body></html>")


class BrowserExLoadHost:
    def __init__(self, *, wait: int = 1, trigger_delay_ms: int = 0) -> None:
        handler = type("BrowserHandler", (BrowserExLoadHandler,), {
            "payload": PAYLOAD,
            "wait_seconds": wait,
            "trigger_delay_ms": trigger_delay_ms,
            "posts": [],
            "rand_seq": 0,
            "rand_times": {},
        })
        self.handler = handler
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)

    def __enter__(self) -> "BrowserExLoadHost":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self.httpd.shutdown()
        self.httpd.server_close()
        return False

    @property
    def page(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}/f/aaaaaaaaaaaa/sample.rar"

    @property
    def posts(self) -> list[tuple[dict[str, str], str]]:
        return list(self.handler.posts)


class HandoffTextTest(unittest.TestCase):
    def test_scopes_cookies_formats_netscape_and_round_trips_handoff(self):
        now = time.time()
        entries = [
            {"name": "xfss", "value": "session-1", "domain": ".ex-load.com",
             "path": "/", "secure": True, "expires": now + 3600,
             "host_only": False},
            {"name": "affiliate", "value": "aff-1", "domain": "ex-load.com",
             "path": "/", "secure": False, "expires": 0, "host_only": True},
            {"name": "hcaptcha", "value": "other", "domain": ".hcaptcha.com",
             "path": "/", "secure": True, "expires": 0, "host_only": False},
            {"name": "expired", "value": "old", "domain": ".ex-load.com",
             "path": "/", "secure": False, "expires": now - 5,
             "host_only": False},
        ]
        scoped = scoped_cookie_entries(entries, "https://ex-load.com/abc/file.html")
        self.assertEqual({item["name"] for item in scoped},
                         {"xfss", "affiliate"})

        lines = format_netscape_cookies(entries, "https://ex-load.com/abc")
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(len(line.split("\t")), 7)
        self.assertTrue(any(line.startswith(".ex-load.com\tTRUE\t/\tTRUE\t")
                            for line in lines))

        text = build_handoff_text(
            "hCaptcha", "token-abcdef123456", entries,
            "https://ex-load.com/abc/file.html")
        parsed, token, error = parse_challenge_input(
            text, "https://ex-load.com/abc/file.html")
        self.assertEqual(error, "")
        self.assertEqual(token, "token-abcdef123456")
        self.assertEqual({item["name"]: item["value"] for item in parsed},
                         {"xfss": "session-1", "affiliate": "aff-1"})
        self.assertNotIn("hcaptcha", text)

    def test_network_cookie_like_values_and_rejections(self):
        future = time.time() + 100
        entry = cookie_entry_from_network({
            "name": "xfss", "value": "v", "domain": ".ex-load.com",
            "path": "/", "secure": True, "expires": int(future)})
        self.assertIsNotNone(entry)
        self.assertFalse(entry["host_only"])
        self.assertEqual(entry["domain"], "ex-load.com")
        self.assertIsNone(cookie_entry_from_network({
            "name": "old", "value": "v", "domain": ".ex-load.com",
            "expires": time.time() - 1}))
        self.assertIsNone(cookie_entry_from_network({
            "name": "bad\nname", "value": "v", "domain": "ex-load.com"}))
        self.assertIsNone(cookie_entry_from_network({
            "name": "bad", "value": "v\tvalue", "domain": "ex-load.com"}))
        token_only = build_handoff_text("hCaptcha", "tok-12345678", [], "https://ex-load.com/x")
        self.assertEqual(token_only, "h-captcha-response=tok-12345678")
        with self.assertRaises(ValueError):
            build_handoff_text("hCaptcha", "bad\ntoken", [], "https://ex-load.com/x")

    def test_proxy_setting_maps_to_chromium_proxy_and_auth(self):
        self.assertIsNone(parse_webengine_proxy(""))
        self.assertIsNone(parse_webengine_proxy("   "))
        self.assertEqual(
            parse_webengine_proxy("proxy.example:3128"),
            ("http://proxy.example:3128", "", ""))
        self.assertEqual(
            parse_webengine_proxy("http://alice:p%40ss@127.0.0.1:8080"),
            ("http://127.0.0.1:8080", "alice", "p@ss"))
        self.assertEqual(
            parse_webengine_proxy("https://proxy.example"),
            ("https://proxy.example:8080", "", ""))
        self.assertEqual(
            parse_webengine_proxy("http://[::1]:3128"),
            ("http://[::1]:3128", "", ""))
        for bad in ("socks5://proxy.example:1080", "http://:8080",
                    "http://proxy.example:notaport"):
            with self.assertRaises(ValueError):
                parse_webengine_proxy(bad)

    def test_proxy_environment_flag_replaces_old_proxy_and_keeps_flags(self):
        quoted = '--user-agent="Mozilla/5.0  Double  Space"'
        with mock.patch.dict(os.environ, {
                "QTWEBENGINE_CHROMIUM_FLAGS":
                    f"--disable-gpu {quoted} --proxy-server=old.example:1",
                "QT_QPA_PLATFORM": "offscreen"}, clear=False):
            prepare_webengine_environment("http://user:pass@proxy.example:3128")
            raw = os.environ["QTWEBENGINE_CHROMIUM_FLAGS"]
            flags = raw.split()
            self.assertIn("--proxy-server=http://proxy.example:3128", flags)
            self.assertIn("--proxy-bypass-list=<-loopback>", flags)
            self.assertIn("--disable-gpu", flags)
            self.assertIn(quoted, raw)
            self.assertFalse(any("old.example" in item for item in flags))
            # A second preparation keeps the existing bypass rule once.
            prepare_webengine_environment("http://proxy.example:3128")
            raw2 = os.environ["QTWEBENGINE_CHROMIUM_FLAGS"]
            self.assertEqual(raw2.count("--proxy-bypass-list=<-loopback>"), 1)
            self.assertIn(quoted, raw2)
        with mock.patch.dict(os.environ, {
                "QTWEBENGINE_CHROMIUM_FLAGS": "--disable-gpu"}, clear=False):
            with self.assertRaises(ValueError):
                prepare_webengine_environment("socks5://proxy.example:1080")
            self.assertEqual(os.environ["QTWEBENGINE_CHROMIUM_FLAGS"],
                             "--disable-gpu")

    def test_embedded_browser_reports_missing_module_cleanly(self):
        with mock.patch("jdlite.browser_challenge.prepare_webengine_environment"):
            with mock.patch.dict("sys.modules", {
                    "PyQt6.QtWebEngineWidgets": None,
                    "PyQt6.QtWebEngineCore": None}):
                available, reason = webengine_status()
        self.assertFalse(available)
        self.assertTrue(reason)

    def test_gui_bootstrap_sets_shared_gl_contexts_before_qapplication(self):
        env = os.environ.copy()
        env.update({
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHONPATH": str(ROOT),
            "XDG_CONFIG_HOME": str(_TMP / "bootstrap-config"),
            "XDG_CACHE_HOME": str(_TMP / "bootstrap-cache"),
            "XDG_DATA_HOME": str(_TMP / "bootstrap-data"),
        })
        code = ("from PyQt6.QtCore import Qt\n"
                "from jdlite.app import create_gui_application\n"
                "app = create_gui_application(['jdlite-bootstrap-test'])\n"
                "print(bool(app.testAttribute("
                "Qt.ApplicationAttribute.AA_ShareOpenGLContexts)))\n"
                "print(bool(app.arguments()))\n")
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, env=env,
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["True", "True"])

    def test_rejecting_during_capture_debounce_does_not_emit_capture(self):
        if _WEBENGINE_IMPORT_ERROR:
            self.skipTest(f"Qt WebEngine unavailable: {_WEBENGINE_IMPORT_ERROR}")
        self.assertTrue(QCoreApplication.arguments(), "QApplication has no program name")
        dialog = BrowserChallengeDialog(
            "uid-cancel", "data:text/html,<h1>cancel</h1>",
            poll_interval_ms=500)
        captured: list[tuple[str, str]] = []
        dialog.captured.connect(lambda uid, text: captured.append((uid, text)))
        try:
            dialog._on_probe({"provider": "hCaptcha", "token": TOKEN})
            self.assertIsNotNone(dialog._pending)
            dialog.reject()
            deadline = time.monotonic() + 0.4
            while time.monotonic() < deadline:
                QApplication.processEvents()
                time.sleep(0.01)
            self.assertEqual(captured, [],
                             "a rejected dialog still emitted a captured token")
            self.assertIsNone(dialog._pending)
        finally:
            dialog.close()
            dialog.deleteLater()
            QApplication.processEvents()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            QApplication.processEvents()


class BrowserChallengeDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _WEBENGINE_IMPORT_ERROR:
            raise unittest.SkipTest(f"Qt WebEngine unavailable: {_WEBENGINE_IMPORT_ERROR}")
        if not QCoreApplication.arguments():
            raise unittest.SkipTest("QApplication has no program name")
        cls.app = QApplication.instance() or _TEST_APP

    def _wait(self, predicate, timeout: float, label: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.02)
        self.fail(f"timed out waiting for {label}")

    def _evaluate(self, page, script: str, *, timeout: float = 15.0):
        box: dict = {"done": False, "value": None}

        def got(value):
            box["value"] = value
            box["done"] = True

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if box["done"]:
                return box["value"]
            if "sent" not in box:
                box["sent"] = True
                page.runJavaScript(script, got)
            time.sleep(0.02)
        self.fail(f"JavaScript timed out: {script[:80]}")

    def test_embedded_page_uses_configured_authenticated_proxy(self):
        if _WEBENGINE_IMPORT_ERROR:
            self.skipTest(f"Qt WebEngine unavailable: {_WEBENGINE_IMPORT_ERROR}")
        expected_auth = "Basic " + base64.b64encode(
            b"proxyuser:proxypass").decode()
        seen: list[tuple[str, str]] = []

        class AuthProxy(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                auth = self.headers.get("Proxy-Authorization") or ""
                seen.append((self.path, auth))
                if auth != expected_auth:
                    self.send_response(407)
                    self.send_header("Proxy-Authenticate",
                                     'Basic realm="jdlite-test"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path in (
                        "http://jdlite-proxy-probe.invalid/handoff",
                        "http://127.0.0.1:54321/handoff"):
                    body = b"<html><body><h1>proxy-ok</h1></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), AuthProxy)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        env = os.environ.copy()
        env.update({
            "QT_QPA_PLATFORM": "offscreen",
            "QTWEBENGINE_CHROMIUM_FLAGS": "--disable-gpu",
            "PYTHONPATH": str(ROOT),
            "XDG_CONFIG_HOME": str(_TMP / "proxy-config"),
            "XDG_CACHE_HOME": str(_TMP / "proxy-cache"),
            "XDG_DATA_HOME": str(_TMP / "proxy-data"),
        })
        port = httpd.server_address[1]
        code = ("import os, sys\n"
                "sys.path.insert(0, os.environ['PYTHONPATH'])\n"
                "from jdlite.browser_challenge import BrowserChallengeDialog\n"
                "from PyQt6.QtCore import Qt, QTimer, QEvent\n"
                "from PyQt6.QtWidgets import QApplication\n"
                "QApplication.setAttribute("
                "Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)\n"
                "app = QApplication(['jdlite-proxy-test'])\n"
                "dialog = BrowserChallengeDialog('uid-proxy', "
                "'http://127.0.0.1:54321/handoff', "
                "proxy='http://proxyuser:proxypass@127.0.0.1:" + str(port) + "', "
                "poll_interval_ms=100)\n"
                "state = {'text': ''}\n"
                "def query():\n"
                "    def got(v):\n"
                "        state['text'] = str(v or '')\n"
                "        if 'proxy-ok' in state['text']:\n"
                "            dialog.close()\n"
                "            QTimer.singleShot(50, app.quit)\n"
                "    dialog.page.runJavaScript("
                "\"document.body ? document.body.innerText : ''\", got)\n"
                "timer = QTimer(); timer.timeout.connect(query); timer.start(250)\n"
                "QTimer.singleShot(15000, app.quit)\n"
                "dialog.show()\n"
                "app.exec()\n"
                "for _ in range(5):\n"
                "    app.processEvents()\n"
                "    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)\n"
                "print(state['text'].strip())\n")
        try:
            result = subprocess.run(
                [sys.executable, "-c", code], cwd=ROOT, env=env,
                capture_output=True, text=True, timeout=30)
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("proxy-ok", result.stdout)
        self.assertTrue(any(
            path == "http://127.0.0.1:54321/handoff"
            and auth == expected_auth for path, auth in seen), seen)

    def test_real_webengine_page_captures_tick_token_and_cookies(self):
        self._check_page_capture(wait=0)

    def test_slow_page_scripts_are_retried_before_widget_capture(self):
        # The Free Download listener arrives after loadFinished, as it can
        # behind a slow proxy; polling must retry the click and still capture.
        self._check_page_capture(wait=0, trigger_delay_ms=500)

    def _check_page_capture(self, *, wait: int, trigger_delay_ms: int = 0):
        with BrowserExLoadHost(wait=wait,
                               trigger_delay_ms=trigger_delay_ms) as server:
            dialog = BrowserChallengeDialog(
                "uid-browser", server.page,
                user_agent="Mozilla/5.0 (X11; Linux x86_64) JDLite-Test",
                poll_interval_ms=100)
            captured: list[tuple[str, str]] = []
            dialog.captured.connect(lambda uid, text: captured.append((uid, text)))
            try:
                dialog.show()
                self._wait(
                    lambda: bool(self._evaluate(
                        dialog.page,
                        "!!document.getElementById('mock-captcha-check')")),
                    15, "the Free Download trigger to clone the hCaptcha widget")
                checked = self._evaluate(
                    dialog.page,
                    "(() => { const cb = document.getElementById('mock-captcha-check');"
                    " cb.click(); return cb.checked; })()")
                self.assertTrue(checked)
                self._wait(lambda: bool(captured), 15, "the browser capture")
                uid, text = captured[0]
                self.assertEqual(uid, "uid-browser")
                entries, token, error = parse_challenge_input(text, server.page)
                self.assertEqual(error, "")
                self.assertEqual(token, TOKEN)
                names = {item["name"]: item["value"] for item in entries}
                self.assertEqual(names.get("browser_js_cookie"), "from-browser")
                self.assertEqual(names.get("xfss"), "browser-session")
                self.assertNotIn("hcaptcha.com", text)
            finally:
                dialog.close()
                dialog.deleteLater()
                self.app.processEvents()
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()


class BrowserChallengeWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _WEBENGINE_IMPORT_ERROR:
            raise unittest.SkipTest(f"Qt WebEngine unavailable: {_WEBENGINE_IMPORT_ERROR}")
        if not QCoreApplication.arguments():
            raise unittest.SkipTest("QApplication has no program name")
        cls.app = QApplication.instance() or _TEST_APP

    @contextmanager
    def _window(self, tmp: Path):
        config = tmp / "config"
        download_dir = tmp / "downloads"
        config.mkdir(parents=True, exist_ok=True)
        download_dir.mkdir(parents=True, exist_ok=True)
        settings = Settings(download_dir=str(download_dir))
        settings.max_concurrent = 1
        settings.chunks_per_file = 1
        settings.tray_enabled = False
        settings.clipboard_monitor = False
        settings.close_to_tray = False
        settings.notify = False
        with (mock.patch("jdlite.manager.config_dir", return_value=config),
              mock.patch("jdlite.ui.mainwindow.config_dir", return_value=config)):
            accounts = AccountStore(tmp / "accounts.json")
            stats = StatsTracker()
            manager = DownloadManager(settings, accounts, stats)
            grabber = LinkGrabber(settings, accounts)
            scheduler = Scheduler(ScheduleStore(config / "schedule.json"))
            window = MainWindow(settings, accounts, stats, manager, grabber,
                                scheduler, apply_theme(self.app, "dark"))
            window.show()
            self.app.processEvents()
            try:
                yield window, manager
            finally:
                for uid in list(window._challenge_browsers):
                    dialog = window._challenge_browsers.pop(uid, None)
                    if dialog is not None:
                        dialog.close()
                        dialog.deleteLater()
                window._ui_timer.stop()
                grabber.stop()
                manager.shutdown()
                window.hide()
                window.deleteLater()
                self.app.processEvents()
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def _wait(self, window: MainWindow, predicate, *, label: str,
              timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            window.manager.tick()
            if predicate():
                return
            time.sleep(0.02)
        state = [(link.name, link.state, link.error)
                 for _pkg, link in window.manager.iter_links()]
        self.fail(f"timed out waiting for {label}: {state}")

    def _evaluate(self, page, script: str, *, timeout: float = 15.0):
        box: dict = {"done": False, "sent": False, "value": None}

        def got(value):
            box["value"] = value
            box["done"] = True

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if box["done"]:
                return box["value"]
            if not box["sent"]:
                box["sent"] = True
                page.runJavaScript(script, got)
            time.sleep(0.02)
        self.fail(f"JavaScript timed out: {script[:80]}")

    def test_exload_hcaptcha_download_from_mainwindow_with_no_solver(self):
        with tempfile.TemporaryDirectory() as tmp, \
                BrowserExLoadHost(wait=1) as server, \
                self._window(Path(tmp)) as (window, manager):
            package = manager.add_package("ExLoadBrowser")
            link = manager.add_link(
                package, url=server.page, name="sample file.rar",
                engine="http", meta={"hoster": "exload"})
            self.assertIsNotNone(link)
            manager.start_all()
            self._wait(window, lambda: link.state == State.CHALLENGE
                       and link.uid in window._challenge_browsers,
                       label="the embedded hCaptcha dialog")
            dialog = window._challenge_browsers[link.uid]
            self.assertTrue(dialog.isVisible())
            self.assertIn("hCaptcha", dialog.windowTitle())
            self.assertIn("tick", dialog.info_label.text().lower())
            self._wait(
                window,
                lambda: bool(self._evaluate(
                    dialog.page,
                    "!!document.getElementById('mock-captcha-check')")),
                label="the ex-load Free Download trigger in WebEngine")
            checked = self._evaluate(
                dialog.page,
                "(() => { const cb = document.getElementById('mock-captcha-check');"
                " cb.click(); return cb.checked; })()")
            self.assertTrue(checked)
            started = time.monotonic()
            self._wait(window, lambda: link.state == State.FINISHED,
                       label="the ex-load download after the tick")
            self.assertGreaterEqual(time.monotonic() - started, 0.9,
                                    "the ex-load countdown was skipped")
            self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
            self.assertTrue(server.posts)
            fields, cookie_header = server.posts[-1]
            self.assertEqual(fields.get("h-captcha-response"), TOKEN)
            self.assertEqual(fields.get("op"), "download2")
            self.assertIn(BROWSER_COOKIE, cookie_header)
            self.assertNotIn(link.uid, window._challenge_browsers,
                             "the captured browser dialog stayed open")
            self.assertNotIn(link.uid, manager._link_captcha_tokens)
            stored = manager._store_path().read_text(encoding="utf-8")
            self.assertNotIn(TOKEN, stored,
                             "the browser-captured token reached downloads.json")

    def test_mainwindow_passes_proxy_setting_to_embedded_browser(self):
        with tempfile.TemporaryDirectory() as tmp, \
                self._window(Path(tmp)) as (window, _manager):
            proxy = "http://user:pass@proxy.example:3128"
            window.settings.proxy = proxy
            url = "https://ex-load.com/example/file.html"
            fake_dialog = mock.MagicMock()
            with mock.patch(
                    "jdlite.ui.mainwindow.webengine_status",
                    return_value=(True, "")) as status, \
                    mock.patch(
                        "jdlite.ui.mainwindow.BrowserChallengeDialog",
                        return_value=fake_dialog) as dialog_class:
                self.assertTrue(window._open_embedded_challenge("uid", url))
                status.assert_called_once_with(proxy)
                self.assertEqual(
                    dialog_class.call_args.kwargs.get("proxy"), proxy)
                self.assertEqual(
                    dialog_class.call_args.kwargs.get("user_agent"),
                    window.settings.user_agent)
            window._challenge_browsers.pop("uid", None)

    def test_fallback_uses_system_browser_and_pasted_token_without_solver(self):
        with tempfile.TemporaryDirectory() as tmp, \
                BrowserExLoadHost(wait=1) as server, \
                self._window(Path(tmp)) as (window, manager):
            package = manager.add_package("ExLoadFallback")
            link = manager.add_link(
                package, url=server.page, name="sample file.rar",
                engine="http", meta={"hoster": "exload"})
            self.assertIsNotNone(link)
            with (mock.patch("jdlite.ui.mainwindow.webengine_status",
                             return_value=(False, "PyQt6-WebEngine is not installed")),
                  mock.patch("jdlite.ui.mainwindow.QDesktopServices.openUrl",
                             return_value=True) as open_url):
                manager.start_all()
                self._wait(window, lambda: link.state == State.CHALLENGE
                           and open_url.called,
                           label="the system-browser fallback")
                self.assertEqual(open_url.call_count, 1)
                self.assertEqual(window._challenge_browsers, {})
                self.assertTrue(window.captcha_dock.isVisible())
                self.assertTrue(window.captcha_panel.token_row.isVisible())
                self.assertIn("Browser opened",
                              window.captcha_panel.message.text())
                # The fallback path still accepts the pasted token and cookies
                # and sends both into the ex-load download2 POST.
                window.captcha_panel.session.setPlainText(
                    "browser_js_cookie=from-browser")
                window.captcha_panel.token_edit.setText(TOKEN)
                window.captcha_panel.resume_button.click()
                self._wait(window, lambda: link.state == State.FINISHED,
                           label="the fallback hand-off download")
            self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
            fields, cookie_header = server.posts[-1]
            self.assertEqual(fields.get("h-captcha-response"), TOKEN)
            self.assertIn(BROWSER_COOKIE, cookie_header)


if __name__ == "__main__":
    unittest.main(verbosity=2)
