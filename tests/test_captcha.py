"""Captcha hand-off: recognition, session import, queue and the real window.

The manager tests use a real local HTTP server whose file is gated by a
Cloudflare-style interstitial.  The final test drives the same flow through
``MainWindow`` widgets: challenge row, dock contents, browser opener, session
paste, resume and the finished download.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

_TMP = Path(tempfile.mkdtemp(prefix="jdlite-captcha-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QObject, QUrl, pyqtSlot  # noqa: E402
from PyQt6.QtGui import QDesktopServices  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.captcha import (  # noqa: E402
    Challenge,
    captcha_response_field,
    classify_document,
    classify_error,
    classify_headers,
    merge_entries,
    parse_challenge_input,
    parse_session,
)
from jdlite.config import Settings  # noqa: E402
from jdlite.engines import JobChallenge, JobError, JobOptions  # noqa: E402
from jdlite.engine_ytdlp import YtdlpJob  # noqa: E402
from jdlite.grabber import LinkGrabber  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.scheduler import Scheduler, ScheduleStore  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.theme import apply_theme  # noqa: E402
from jdlite.ui.downloadview import COL_PROGRESS, COL_STATUS, PROGRESS_ROLE  # noqa: E402
from jdlite.ui.mainwindow import MainWindow  # noqa: E402

try:
    from server import LocalServer  # noqa: E402
except ImportError:  # ``python -m unittest tests.test_captcha``
    from tests.server import LocalServer  # noqa: E402


PAYLOAD = bytes(range(256)) * 1024 + b"captcha-handoff"


class _UrlHandler(QObject):
    """A harmless QDesktopServices scheme handler; never opens a browser."""

    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    @pyqtSlot(QUrl)
    def handle(self, url: QUrl) -> None:
        self.urls.append(url.toString())


class ChallengeDetectionTest(unittest.TestCase):
    def test_cloudflare_and_provider_pages(self):
        cloudflare = (b"<html><head><title>Just a moment...</title></head>"
                      b"<body><script>window._cf_chl_opt={}</script></body></html>")
        found = classify_document(cloudflare, status=403,
                                  content_type="text/html; charset=utf-8")
        self.assertIsInstance(found, Challenge)
        self.assertEqual(found.provider, "Cloudflare")

        recaptcha = (b"<html><body><form action='/verify'>"
                     b"<div class='g-recaptcha'></div>"
                     b"<p>Please verify you are human.</p></form></body></html>")
        found = classify_document(recaptcha, status=200, content_type="text/html")
        self.assertIsNotNone(found)
        self.assertEqual(found.provider, "reCAPTCHA")

        hcaptcha = (b"<html><body><form><div class='h-captcha'></div>"
                    b"<p>Verify you are human.</p></form></body></html>")
        found = classify_document(hcaptcha, status=200, content_type="text/html")
        self.assertIsNotNone(found)
        self.assertEqual(found.provider, "hCaptcha")

        generic = (b"<html><body><form action='/download'>"
                   b"<input name='captcha'> <p>Enter the captcha code.</p>"
                   b"</form></body></html>")
        found = classify_document(generic, status=200, content_type="text/html")
        self.assertIsNotNone(found)
        self.assertEqual(found.provider, "Captcha")

        turnstile = (b"<html><body><div class='cf-turnstile'></div>"
                     b"<p>Verify you are human.</p></body></html>")
        found = classify_document(turnstile, status=200, content_type="text/html")
        self.assertIsNotNone(found)
        self.assertEqual(found.provider, "Cloudflare Turnstile")

    def test_negative_documents_do_not_become_challenges(self):
        article = (b"<html><head><title>A short history of captchas</title></head>"
                   b"<body><p>Captchas were invented to stop bots.</p></body></html>")
        self.assertIsNone(classify_document(article, status=200,
                                            content_type="text/html"))
        denied = b"<html><body><h1>Access denied</h1></body></html>"
        self.assertIsNone(classify_document(denied, status=403,
                                            content_type="text/html"))
        self.assertIsNone(classify_document(b'{"error":"captcha required"}',
                                            status=403,
                                            content_type="application/json"))
        self.assertIsNone(classify_document(b"", status=403, content_type="text/html"))
        # A normal 403 page that merely links to Cloudflare is not a challenge.
        normal = (b"<html><body><p>Forbidden. Protected by Cloudflare.</p>"
                  b"</body></html>")
        self.assertIsNone(classify_document(normal, status=403,
                                            content_type="text/html"))

    def test_challenge_headers(self):
        found = classify_headers({"cf-mitigated": "challenge"})
        self.assertIsNotNone(found)
        self.assertEqual(found.provider, "Cloudflare")
        found = classify_headers({"X-Amzn-Waf-Action": "CAPTCHA"})
        self.assertIsNotNone(found)
        self.assertEqual(found.provider, "AWS WAF")
        self.assertIsNone(classify_headers({"cf-mitigated": "none"}))
        self.assertIsNone(classify_headers({}))

    def test_ytdlp_errors(self):
        found = classify_error(
            "ERROR: [youtube] abc: Sign in to confirm you're not a bot. "
            "Use --cookies-from-browser or --cookies for the authentication.")
        self.assertEqual(found.provider, "YouTube")
        found = classify_error("ERROR: this video needs a captcha")
        self.assertEqual(found.provider, "Captcha")
        found = classify_error("HTTP Error 403: Cloudflare challenge required")
        self.assertEqual(found.provider, "Cloudflare")
        self.assertIsNone(classify_error("ERROR: Unsupported URL: https://x"))
        self.assertIsNone(classify_error(""))

    def test_state_label_and_pending(self):
        self.assertEqual(State.label(State.CHALLENGE), "Captcha required")
        self.assertIn(State.CHALLENGE, State.PENDING)


class SessionParsingTest(unittest.TestCase):
    def test_cookie_header_is_scoped_to_the_link_host(self):
        entries, error = parse_session(
            "Cookie: session=passed; theme=dark", "http://127.0.0.1:8080/file.bin")
        self.assertEqual(error, "")
        self.assertEqual({item["name"] for item in entries}, {"session", "theme"})
        for item in entries:
            self.assertEqual(item["domain"], "127.0.0.1")
            self.assertTrue(item["host_only"])
            self.assertFalse(item["secure"])
            self.assertEqual(item["path"], "/")

        secure, error = parse_session("session=x", "https://example.com/a")
        self.assertEqual(error, "")
        self.assertTrue(secure[0]["secure"])

    def test_netscape_export_filters_other_domains(self):
        text = ("# Netscape HTTP Cookie File\n"
                ".example.com\tTRUE\t/\tTRUE\t2147483647\tsession\tpassed\n"
                "evil.example\tFALSE\t/\tFALSE\t0\ttracker\tno\n")
        entries, error = parse_session(text, "https://www.example.com/download")
        self.assertEqual(error, "")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["name"], "session")
        self.assertEqual(entries[0]["domain"], "example.com")
        self.assertFalse(entries[0]["host_only"])
        self.assertTrue(entries[0]["secure"])

    def test_unrelated_or_malformed_sessions_are_refused(self):
        unrelated = ("# Netscape HTTP Cookie File\n"
                     "other.example\tFALSE\t/\tFALSE\t0\tsession\tx\n")
        entries, error = parse_session(unrelated, "https://example.com/a")
        self.assertEqual(entries, [])
        self.assertIn("No cookies for example.com", error)

        entries, error = parse_session("not a cookie at all",
                                       "https://example.com/a")
        self.assertEqual(entries, [])
        self.assertIn("does not look like a session", error)

        entries, error = parse_session("", "https://example.com/a")
        self.assertEqual(entries, [])
        self.assertIn("Paste the cookies", error)

        entries, error = parse_session("x=1", "https://example.com/a")
        self.assertEqual(error, "")
        self.assertEqual(entries[0]["name"], "x")

    def test_handoff_input_accepts_token_cookies_or_both(self):
        self.assertEqual(captcha_response_field("hCaptcha"), "h-captcha-response")
        self.assertEqual(captcha_response_field("reCAPTCHA"), "g-recaptcha-response")
        self.assertEqual(captcha_response_field("Cloudflare Turnstile"),
                         "cf-turnstile-response")
        self.assertEqual(captcha_response_field("Cloudflare"), "")

        entries, token, error = parse_challenge_input(
            "h-captcha-response=token-123", "https://ex-load.com/abc")
        self.assertEqual((entries, token, error), ([], "token-123", ""))

        entries, token, error = parse_challenge_input(
            "session=passed\ng-recaptcha-response: token-456",
            "https://ex-load.com/abc")
        self.assertEqual(error, "")
        self.assertEqual(token, "token-456")
        self.assertEqual([(item["name"], item["value"]) for item in entries],
                         [("session", "passed")])

        entries, token, error = parse_challenge_input(
            "captcha-token = quoted-token", "https://ex-load.com/abc")
        self.assertEqual((entries, token, error),
                         ([], "quoted-token", ""))

        entries, token, error = parse_challenge_input(
            "h-captcha-response=\nnot a cookie at all",
            "https://ex-load.com/abc")
        self.assertEqual(entries, [])
        self.assertEqual(token, "")
        self.assertIn("does not look like a session", error)

        entries, token, error = parse_challenge_input(
            "", "https://ex-load.com/abc")
        self.assertEqual((entries, token), ([], ""))
        self.assertIn("Paste the cookies", error)

    def test_merge_replaces_same_cookie(self):
        old = [{"name": "session", "value": "old", "domain": "example.com",
                "path": "/", "host_only": True, "secure": False, "expires": 0}]
        new = [{"name": "session", "value": "new", "domain": "example.com",
                "path": "/", "host_only": True, "secure": False, "expires": 0},
               {"name": "theme", "value": "dark", "domain": "example.com",
                "path": "/", "host_only": True, "secure": False, "expires": 0}]
        merged = merge_entries(old, new)
        self.assertEqual(len(merged), 2)
        values = {item["name"]: item["value"] for item in merged}
        self.assertEqual(values, {"session": "new", "theme": "dark"})


class HttpChallengeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @contextmanager
    def _manager(self, tmp: str, settings: Settings | None = None):
        config = Path(tmp) / "config"
        config.mkdir(parents=True, exist_ok=True)
        settings = settings or Settings(download_dir=str(Path(tmp) / "downloads"))
        settings.tray_enabled = False
        settings.clipboard_monitor = False
        with mock.patch("jdlite.manager.config_dir", return_value=config):
            manager = DownloadManager(
                settings, AccountStore(Path(tmp) / "accounts.json"), StatsTracker())
            try:
                yield manager
            finally:
                manager.shutdown()

    def _wait(self, manager: DownloadManager, predicate, *, label: str,
              timeout: float = 25.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.app.processEvents()
            manager.tick()
            if predicate():
                return
            time.sleep(0.02)
        state = [(link.name, link.state, link.error)
                 for _pkg, link in manager.iter_links()]
        self.fail(f"timed out waiting for {label}: {state}")

    def test_challenge_opens_once_imports_session_and_downloads(self):
        opened: list[str] = []
        notes: list[tuple[str, str]] = []
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed") as server,
              self._manager(tmp) as manager):
            manager.browser_opener = lambda url: opened.append(url) or True
            manager.notification.connect(lambda title, text: notes.append((title, text)))
            package = manager.add_package("Captcha")
            link = manager.add_link(package, url=server.url("/captcha.bin"),
                                    name="film.bin", size=len(PAYLOAD))
            self.assertIsNotNone(link)
            dest = Path(link.path)
            manager.start_all()
            self._wait(manager, lambda: link.state == State.CHALLENGE,
                       label="the challenge")

            self.assertEqual(State.label(link.state), "Captcha required")
            queue = manager.captcha_queue()
            self.assertEqual(len(queue), 1)
            self.assertEqual(queue[0].uid, link.uid)
            self.assertEqual(queue[0].provider, "Cloudflare")
            self.assertTrue(queue[0].opened)
            self.assertEqual(opened, [server.url("/captcha.bin")])
            self.assertTrue(any(title == "Captcha required" for title, _ in notes))
            self.assertFalse(dest.exists())
            self.assertTrue(link.is_pending())
            self.assertIn(link.url, manager.urls_in_queue())

            # A wrong paste must not resume or lose the challenge.
            for bogus in ("", "not a cookie at all",
                          "# Netscape HTTP Cookie File\n"
                          "elsewhere.example\tFALSE\t/\tFALSE\t0\tx\ty\n"):
                error = manager.resume_challenge(link.uid, bogus)
                self.assertTrue(error, f"{bogus!r} was accepted")
                self.assertEqual(link.state, State.CHALLENGE)
                self.assertEqual(len(manager.captcha_queue()), 1)
                self.assertFalse(dest.exists())

            error = manager.resume_challenge(link.uid, "session=passed")
            self.assertEqual(error, "")
            self.assertEqual(link.state, State.QUEUED)
            self.assertEqual(manager.captcha_queue(), [])
            self._wait(manager, lambda: link.state == State.FINISHED,
                       label="the resumed download")
            self.assertEqual(dest.read_bytes(), PAYLOAD)
            self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(),
                             hashlib.sha256(PAYLOAD).hexdigest())
            self.assertIn("session=passed", server.last_challenge_cookie())
            self.assertGreaterEqual(server.challenge_hits(), 1)

    def test_plain_403_is_a_failure_not_a_captcha(self):
        opened: list[str] = []
        plain = b"<html><body><h1>Access denied</h1></body></html>"
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/locked.bin",
                          challenge_cookie="session=passed",
                          challenge_page=plain) as server,
              self._manager(tmp) as manager):
            manager.browser_opener = lambda url: opened.append(url) or True
            package = manager.add_package("Locked")
            link = manager.add_link(package, url=server.url("/locked.bin"),
                                    name="locked.bin")
            manager.start_all()
            self._wait(manager, lambda: link.state == State.FAILED,
                       label="the rejected download")
            # A 403 is permanent, so it must settle as an ordinary failure.
            self.assertEqual(link.state, State.FAILED)
            self.assertIn("403", link.error)
            self.assertEqual(manager.captcha_queue(), [])
            self.assertEqual(opened, [])
            self.assertFalse(Path(link.path).exists())

    def test_header_only_challenge_and_final_redirect_url(self):
        opened: list[str] = []
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed",
                          challenge_page=b"",
                          challenge_headers={"cf-mitigated": "challenge"}) as server,
              self._manager(tmp) as manager):
            manager.browser_opener = lambda url: opened.append(url) or True
            package = manager.add_package("Header")
            link = manager.add_link(package, url=server.url("/captcha.bin"),
                                    name="header.bin", size=len(PAYLOAD))
            manager.start_all()
            self._wait(manager, lambda: link.state == State.CHALLENGE,
                       label="the header-only challenge")
            self.assertEqual(manager.captcha_queue()[0].provider, "Cloudflare")
            self.assertEqual(opened, [server.url("/captcha.bin")])
            self.assertEqual(manager.resume_challenge(link.uid,
                                                      "session=passed"), "")
            self._wait(manager, lambda: link.state == State.FINISHED,
                       label="the header challenge resume")
            self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)

    def test_mid_download_challenge_is_handed_off(self):
        opened: list[str] = []
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_mid_after=1,
                          challenge_status=200,
                          challenge_cookie="session=passed") as server,
              self._manager(tmp) as manager):
            manager.browser_opener = lambda url: opened.append(url) or True
            package = manager.add_package("MidCaptcha")
            link = manager.add_link(package, url=server.url("/file.bin"),
                                    name="mid.bin", size=len(PAYLOAD))
            manager.start_all()
            self._wait(manager, lambda: link.state == State.CHALLENGE,
                       label="the mid-download challenge")
            self.assertEqual(len(manager.captcha_queue()), 1)
            self.assertEqual(opened, [server.url("/file.bin")])
            self.assertIn("Cloudflare", manager.captcha_queue()[0].reason)
            partial = Path(link.path + ".part")
            if partial.exists():
                # The challenge page must never be treated as payload.
                self.assertNotIn(b"<html", partial.read_bytes().lower())
            self.assertEqual(manager.resume_challenge(link.uid,
                                                      "session=passed"), "")
            self._wait(manager, lambda: link.state == State.FINISHED,
                       label="the mid-download resume")
            self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)

    def test_single_stream_mid_download_challenge_is_handed_off(self):
        opened: list[str] = []
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, support_ranges=False,
                          challenge_mid_after=1,
                          challenge_status=200,
                          challenge_cookie="session=passed") as server,
              self._manager(tmp) as manager):
            manager.browser_opener = lambda url: opened.append(url) or True
            package = manager.add_package("StreamCaptcha")
            link = manager.add_link(package, url=server.url("/file.bin"),
                                    name="stream.bin", size=len(PAYLOAD))
            manager.start_all()
            self._wait(manager, lambda: link.state == State.CHALLENGE,
                       label="the single-stream mid-download challenge")
            self.assertEqual(opened, [server.url("/file.bin")])
            self.assertEqual(manager.resume_challenge(link.uid,
                                                      "session=passed"), "")
            self._wait(manager, lambda: link.state == State.FINISHED,
                       label="the single-stream mid-download resume")
            self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)

    def test_206_html_challenge_is_handed_off(self):
        # (ranges, requests before the interstitial): mid-segment, mid-stream,
        # and a challenge on the very first probe.  The last one used to be
        # saved as a Finished 230-byte HTML page because a 206 page was not
        # inspected and had no usable Content-Range size.
        for ranges, mid_after in ((True, 1), (False, 1), (True, 0)):
            with self.subTest(ranges=ranges, mid_after=mid_after):
                opened: list[str] = []
                with (tempfile.TemporaryDirectory() as tmp,
                      LocalServer(PAYLOAD, support_ranges=ranges,
                                  challenge_mid_after=mid_after,
                                  challenge_status=206,
                                  challenge_cookie="session=passed") as server,
                      self._manager(tmp) as manager):
                    manager.browser_opener = lambda url: opened.append(url) or True
                    package = manager.add_package(
                        f"Challenge206-{ranges}-{mid_after}")
                    link = manager.add_link(
                        package, url=server.url("/file.bin"),
                        name=f"challenge206-{ranges}-{mid_after}.bin",
                        size=len(PAYLOAD))
                    manager.start_all()
                    self._wait(manager, lambda: link.state == State.CHALLENGE,
                               label=f"the 206 HTML challenge ({ranges}, {mid_after})")
                    self.assertNotEqual(link.state, State.FINISHED)
                    self.assertFalse(Path(link.path).exists())
                    self.assertEqual(opened, [server.url("/file.bin")])
                    self.assertEqual(manager.resume_challenge(
                        link.uid, "session=passed"), "")
                    self._wait(manager, lambda: link.state == State.FINISHED,
                               label=f"the 206 resume ({ranges}, {mid_after})")
                    self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)

    def test_redirected_challenge_opens_the_final_page(self):
        opened: list[str] = []
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed") as server,
              self._manager(tmp) as manager):
            server.handler.redirect_to = server.url("/captcha.bin")
            manager.browser_opener = lambda url: opened.append(url) or True
            package = manager.add_package("Redirect")
            link = manager.add_link(package, url=server.url("/redirect-away"),
                                    name="redirect.bin", size=len(PAYLOAD))
            manager.start_all()
            self._wait(manager, lambda: link.state == State.CHALLENGE,
                       label="the redirected challenge")
            self.assertEqual(opened, [server.url("/captcha.bin")])
            self.assertEqual(manager.captcha_queue()[0].url,
                             server.url("/captcha.bin"))
            self.assertEqual(manager.resume_challenge(link.uid,
                                                      "session=passed"), "")
            self._wait(manager, lambda: link.state == State.FINISHED,
                       label="the redirected download")
            self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)

    def test_paused_queue_does_not_open_a_browser(self):
        opened: list[str] = []
        with (tempfile.TemporaryDirectory() as tmp,
              self._manager(tmp) as manager):
            manager.browser_opener = lambda url: opened.append(url) or True
            package = manager.add_package("Paused")
            link = manager.add_link(package, url="http://127.0.0.1:9/paused.bin",
                                    name="paused.bin")
            manager.pause_all()
            manager._enter_challenge(package, link, "Cloudflare browser check",
                                     "Cloudflare", 403)
            self.assertEqual(link.state, State.CHALLENGE)
            self.assertEqual(len(manager.captcha_queue()), 1)
            self.assertEqual(opened, [])
            # The guard is central: resuming/starting the queue may open it.
            manager._running = True
            manager._open_head_challenge()
            self.assertEqual(opened, [link.url])
            self.assertTrue(manager.captcha_queue()[0].opened)

    def test_queue_opens_only_the_head_then_the_next(self):
        opened: list[str] = []
        settings = Settings(download_dir=str(Path(tempfile.mkdtemp()) / "downloads"))
        settings.max_concurrent = 2
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed") as server,
              self._manager(tmp, settings) as manager):
            manager.browser_opener = lambda url: opened.append(url) or True
            package = manager.add_package("Queue")
            first = manager.add_link(package, url=server.url("/captcha.bin?one"),
                                     name="one.bin", size=len(PAYLOAD))
            second = manager.add_link(package, url=server.url("/captcha.bin?two"),
                                      name="two.bin", size=len(PAYLOAD))
            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            manager.start_all()
            self._wait(manager, lambda: len(manager.captcha_queue()) == 2,
                       label="two challenges")
            entries = manager.captcha_queue()
            self.assertEqual(len(opened), 1,
                             "only the queue head may open a browser tab")
            self.assertTrue(entries[0].opened)
            self.assertFalse(entries[1].opened)
            self.assertEqual(opened[0], entries[0].url)

            head_uid = entries[0].uid
            self.assertEqual(manager.resume_challenge(head_uid, "session=passed"), "")
            self._wait(manager, lambda: len(manager.captcha_queue()) == 1,
                       label="the second challenge head")
            self.assertEqual(len(opened), 2,
                             "resolving the head must hand off the next link")
            self.assertEqual(opened[1], entries[1].url)
            self.assertTrue(manager.captcha_queue()[0].opened)

            self.assertEqual(
                manager.resume_challenge(entries[1].uid, "session=passed"), "")
            first_link = manager.lookup(first.uid)[1]
            second_link = manager.lookup(second.uid)[1]
            self._wait(manager, lambda: (first_link.state == State.FINISHED
                                         and second_link.state == State.FINISHED),
                       label="both resumed downloads")
            self.assertEqual(Path(first_link.path).read_bytes(), PAYLOAD)
            self.assertEqual(Path(second_link.path).read_bytes(), PAYLOAD)
            self.assertEqual(manager.captcha_queue(), [])

    def test_skip_and_remove_clear_the_queue(self):
        opened: list[str] = []
        settings = Settings(download_dir=str(Path(tempfile.mkdtemp()) / "downloads"))
        settings.max_concurrent = 2
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed") as server,
              self._manager(tmp, settings) as manager):
            manager.browser_opener = lambda url: opened.append(url) or True
            package = manager.add_package("Queue")
            first = manager.add_link(package, url=server.url("/captcha.bin?one"),
                                     name="one.bin")
            second = manager.add_link(package, url=server.url("/captcha.bin?two"),
                                      name="two.bin")
            manager.start_all()
            self._wait(manager, lambda: len(manager.captcha_queue()) == 2,
                       label="two challenges")
            head = manager.captcha_queue()[0]
            link = manager.lookup(head.uid)[1]
            self.assertTrue(manager.skip_challenge(head.uid))
            self.assertEqual(link.state, State.FAILED)
            self.assertEqual(link.error, "captcha not solved")
            self.assertEqual(len(manager.captcha_queue()), 1)
            self.assertEqual(len(opened), 2,
                             "skipping the head must hand off the next link")
            self.assertFalse(manager.skip_challenge(head.uid))

            other = manager.captcha_queue()[0]
            manager.remove_links([other.uid])
            self.assertEqual(manager.captcha_queue(), [])
            self.assertIsNone(manager.lookup(other.uid))

    def test_ytdlp_challenge_imports_session_for_its_retry(self):
        opened: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            seen = folder / "cookie-seen.txt"
            fake = folder / "fake-yt-dlp"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "out = pathlib.Path(args[args.index('-o') + 1])\n"
                f"seen = pathlib.Path({str(seen)!r})\n"
                "cookies = None\n"
                "if '--cookies' in args:\n"
                "    cookies = pathlib.Path(args[args.index('--cookies') + 1]).read_text()\n"
                "if not cookies or 'session\\tpassed' not in cookies:\n"
                "    print(\"ERROR: [youtube] abc: Sign in to confirm you're not a bot.\")\n"
                "    sys.exit(1)\n"
                "seen.write_text(cookies)\n"
                "out.write_bytes(b'yt-dlp-video')\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            settings = Settings(download_dir=str(folder / "downloads"))
            settings.ytdlp_path = str(fake)
            settings.max_concurrent = 1
            with self._manager(tmp, settings) as manager:
                manager.browser_opener = lambda url: opened.append(url) or True
                package = manager.add_package("Media")
                link = manager.add_link(
                    package, url="https://example.com/watch", name="clip.mp4",
                    engine="ytdlp")
                self.assertIsNotNone(link)
                manager.start_all()
                self._wait(manager, lambda: link.state == State.CHALLENGE,
                           label="the yt-dlp bot check")
                self.assertEqual(manager.captcha_queue()[0].provider, "YouTube")
                self.assertEqual(len(opened), 1)
                self.assertFalse(Path(link.path).exists())

                error = manager.resume_challenge(link.uid, "session=passed")
                self.assertEqual(error, "")
                self._wait(manager, lambda: link.state == State.FINISHED,
                           label="the yt-dlp retry")
                self.assertEqual(Path(link.path).read_bytes(), b"yt-dlp-video")
                self.assertIn("session\tpassed", seen.read_text(encoding="utf-8"))
                self.assertEqual(manager.captcha_queue(), [])

    def test_challenge_queue_survives_restart_and_can_resume(self):
        opened: list[str] = []
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed") as server):
            with self._manager(tmp) as manager:
                manager.browser_opener = lambda url: opened.append(url) or True
                package = manager.add_package("Restart")
                link = manager.add_link(package, url=server.url("/captcha.bin"),
                                        name="restart.bin", size=len(PAYLOAD))
                manager.start_all()
                self._wait(manager, lambda: link.state == State.CHALLENGE,
                           label="the first challenge")
                uid = link.uid
                self.assertEqual(len(manager.captcha_queue()), 1)

            with self._manager(tmp) as restarted:
                # Restoring a queue is not permission to open a browser tab.
                self.assertIsNone(restarted.browser_opener)
                found = restarted.lookup(uid)
                self.assertIsNotNone(found)
                link = found[1]
                self.assertEqual(link.state, State.CHALLENGE)
                queue = restarted.captcha_queue()
                self.assertEqual(len(queue), 1)
                self.assertEqual(queue[0].uid, uid)
                self.assertFalse(queue[0].opened)
                self.assertIn("Cloudflare", queue[0].reason)
                self.assertFalse(Path(link.path).exists())

                restarted.browser_opener = lambda url: opened.append(url) or True
                self.assertEqual(
                    restarted.resume_challenge(uid, "session=passed"), "")
                self._wait(restarted, lambda: link.state == State.FINISHED,
                           label="the download after restart")
                self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
                self.assertEqual(restarted.captcha_queue(), [])


class YtdlpChallengeTest(unittest.TestCase):
    def _fake(self, folder: Path, body: str) -> Path:
        path = folder / "fake-yt-dlp"
        path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_bot_check_becomes_a_challenge(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            fake = self._fake(folder, (
                "import sys\n"
                "print(\"ERROR: [youtube] abc: Sign in to confirm you're not a bot. \"\n"
                "      \"Use --cookies-from-browser or --cookies for the authentication.\")\n"
                "sys.exit(1)\n"))
            options = JobOptions(dest=folder / "movie.mp4", ytdlp_path=str(fake))
            job = YtdlpJob("https://www.youtube.com/watch?v=abc", options)
            with self.assertRaises(JobChallenge) as caught:
                job.run()
            self.assertEqual(caught.exception.provider, "YouTube")
            self.assertIn("sign-in", caught.exception.reason)

    def test_other_ytdlp_errors_stay_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            fake = self._fake(folder, (
                "import sys\n"
                "print('ERROR: Unsupported URL: https://example.com/x')\n"
                "sys.exit(1)\n"))
            options = JobOptions(dest=folder / "movie.mp4", ytdlp_path=str(fake))
            job = YtdlpJob("https://example.com/x", options)
            with self.assertRaises(JobError) as caught:
                job.run()
            self.assertNotIsInstance(caught.exception, JobChallenge)


class CaptchaWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @contextmanager
    def _window(self, download_dir: str, config: Path):
        config.mkdir(parents=True, exist_ok=True)
        settings = Settings(download_dir=download_dir)
        settings.max_concurrent = 1
        settings.chunks_per_file = 2
        settings.tray_enabled = False
        settings.clipboard_monitor = False
        settings.close_to_tray = False
        settings.notify = False
        with (mock.patch("jdlite.manager.config_dir", return_value=config),
              mock.patch("jdlite.ui.mainwindow.config_dir", return_value=config)):
            accounts = AccountStore(Path(download_dir) / "accounts.json")
            stats = StatsTracker()
            manager = DownloadManager(settings, accounts, stats)
            grabber = LinkGrabber(settings, accounts)
            scheduler = Scheduler(ScheduleStore(config / "schedule.json"))
            colors = apply_theme(self.app, "dark")
            window = MainWindow(settings, accounts, stats, manager, grabber,
                                scheduler, colors)
            window.show()
            self.app.processEvents()
            try:
                yield window, manager
            finally:
                window._ui_timer.stop()
                grabber.stop()
                manager.shutdown()
                window.hide()
                window.deleteLater()
                self.app.processEvents()
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def _wait(self, window: MainWindow, predicate, *, label: str,
              timeout: float = 25.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.app.processEvents()
            window.manager.tick()
            if predicate():
                return
            time.sleep(0.02)
        state = [(link.name, link.state, link.error)
                 for _pkg, link in window.manager.iter_links()]
        self.fail(f"timed out waiting for {label}: {state}")

    def test_real_window_hand_off_import_and_resume(self):
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed") as server,
              self._window(str(Path(tmp) / "downloads"),
                           Path(tmp) / "config") as (window, manager)):
            QApplication.clipboard().clear()
            with mock.patch("jdlite.ui.mainwindow.QDesktopServices.openUrl",
                            return_value=True) as open_url:
                package = manager.add_package("WindowCaptcha")
                link = manager.add_link(package, url=server.url("/captcha.bin"),
                                        name="window.bin", size=len(PAYLOAD))
                self.assertIsNotNone(link)
                manager.start_all()
                self._wait(window, lambda: link.state == State.CHALLENGE,
                           label="the window's challenge")
                self.app.processEvents()

                # The real dock is revealed with the challenge and its row
                # shows the waiting state without progress.
                self.assertTrue(window.captcha_dock.isVisible())
                self.assertEqual(window.captcha_panel.list.count(), 1)
                self.assertIn("window.bin", window.captcha_panel.list.item(0).text())
                self.assertIn("Cloudflare",
                              window.captcha_panel.list.item(0).text())
                self.assertEqual(window.actions["captchas"].text(),
                                 "Hand-off (1)")
                self.assertTrue(window.actions["captchas"].isChecked())
                # Hiding the window to the tray must not make the action claim
                # the dock is gone: it is still logically present.
                window.hide()
                self.app.processEvents()
                manager.challengesChanged.emit()
                self.app.processEvents()
                self.assertTrue(window.actions["captchas"].isChecked())
                window.show()
                self.app.processEvents()
                row = window.tree._link_items[link.uid]
                self.assertEqual(row.text(COL_STATUS), "Captcha required")
                progress = row.data(COL_PROGRESS, PROGRESS_ROLE)
                self.assertIsInstance(progress, dict)
                # The known size gives an honest 0%, never a completed bar.
                self.assertEqual(progress.get("progress"), 0.0)

                # The window's opener, not a helper, handed the URL to the
                # desktop exactly once.
                open_url.assert_called_once()
                self.assertEqual(open_url.call_args.args[0].toString(),
                                 server.url("/captcha.bin"))
                self.assertFalse(Path(link.path).exists())

                # A rejected paste is explained in the dock and leaves the
                # challenged link untouched.
                window.captcha_panel.session.setPlainText("not a cookie at all")
                window.captcha_panel.resume_button.click()
                self.app.processEvents()
                self.assertEqual(link.state, State.CHALLENGE)
                self.assertIn("does not look like",
                              window.captcha_panel.message.text().lower())
                self.assertEqual(len(manager.captcha_queue()), 1)

                # Importing through the real widget resumes and finishes the
                # download; the dock leaves and the row renders Finished.
                window.captcha_panel.session.setPlainText("session=passed")
                window.captcha_panel.resume_button.click()
                self._wait(window, lambda: link.state == State.FINISHED,
                           label="the window's resumed download")
                self.app.processEvents()
                self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
                row = window.tree._link_items[link.uid]
                self.assertEqual(row.text(COL_STATUS), "Finished")
                progress = row.data(COL_PROGRESS, PROGRESS_ROLE)
                self.assertEqual(progress.get("progress"), 1.0)
                self.assertEqual(progress.get("text"), "100%")
                self.assertEqual(manager.captcha_queue(), [])
                self.assertEqual(window.actions["captchas"].text(), "Hand-off")
                self.assertFalse(window.captcha_dock.isVisible())
                self.assertIn("session=passed", server.last_challenge_cookie())

    def test_window_browser_failure_is_visible(self):
        with (tempfile.TemporaryDirectory() as tmp,
              self._window(str(Path(tmp) / "downloads"),
                           Path(tmp) / "config") as (window, _manager)):
            url = "https://example.com/captcha?token=test"
            with mock.patch("jdlite.ui.mainwindow.QDesktopServices.openUrl",
                            return_value=False):
                self.assertFalse(window._open_in_browser(url))
            message = window.statusBar().currentMessage()
            self.assertIn("Could not open the captcha", message)
            self.assertIn(url, message)

    def test_tree_browser_failure_is_visible(self):
        with (tempfile.TemporaryDirectory() as tmp,
              self._window(str(Path(tmp) / "downloads"),
                           Path(tmp) / "config") as (window, manager)):
            url = "https://example.com/link?token=tree"
            package = manager.add_package("Tree browser")
            link = manager.add_link(package, url=url, name="tree.bin")
            self.assertIsNotNone(link)
            with mock.patch("jdlite.ui.mainwindow.QDesktopServices.openUrl",
                            return_value=False):
                window._on_tree_action("open_browser", [link.uid])
            message = window.statusBar().currentMessage()
            self.assertIn("Could not open the link", message)
            self.assertIn(url, message)

    def test_window_browser_opener_reaches_desktop_services(self):
        with (tempfile.TemporaryDirectory() as tmp,
              self._window(str(Path(tmp) / "downloads"),
                           Path(tmp) / "config") as (window, _manager)):
            handler = _UrlHandler()
            QDesktopServices.setUrlHandler("jdlite-captcha-test", handler,
                                           "handle")
            try:
                opened = window._open_in_browser(
                    "jdlite-captcha-test://challenge")
            finally:
                QDesktopServices.setUrlHandler("jdlite-captcha-test", None, None)
            self.assertTrue(opened)
            self.assertEqual(handler.urls, ["jdlite-captcha-test://challenge"])

    def test_auto_opened_head_becomes_the_selected_row(self):
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed") as server,
              self._window(str(Path(tmp) / "downloads"),
                           Path(tmp) / "config") as (window, manager)):
            with mock.patch("jdlite.ui.mainwindow.QDesktopServices.openUrl",
                            return_value=True):
                package = manager.add_package("HeadSelection")
                first = manager.add_link(package, url=server.url("/captcha.bin"),
                                         name="a.bin", size=len(PAYLOAD),
                                         skip_duplicates=False)
                second = manager.add_link(package, url=server.url("/captcha.bin"),
                                          name="b.bin", size=len(PAYLOAD),
                                          skip_duplicates=False)
                third = manager.add_link(package, url=server.url("/captcha.bin"),
                                         name="c.bin", size=len(PAYLOAD),
                                         skip_duplicates=False)
                # New links are queued. Park the later two so the first one
                # alone reaches the challenge; starting three loopback jobs at
                # once makes their queue order a thread race.
                second.state = State.PAUSED
                third.state = State.PAUSED
                # Start one at a time so the queue order is the start order.
                manager.start_links([first.uid])
                self._wait(window, lambda: len(manager.captcha_queue()) == 1,
                           label="the first queued challenge")
                manager.start_links([second.uid])
                self._wait(window, lambda: len(manager.captcha_queue()) == 2,
                           label="the second queued challenge")
                manager.start_links([third.uid])
                self._wait(window, lambda: len(manager.captcha_queue()) == 3,
                           label="three queued challenges")
                self.app.processEvents()
                self.assertEqual(manager.captcha_queue()[0].uid, first.uid)
                # The user looks at the third entry; skipping the head must
                # still select the next entry the browser actually opens.
                self.assertTrue(window.captcha_panel.select_challenge(third.uid))
                self.app.processEvents()
                self.assertEqual(window.captcha_panel.selected_uid(), third.uid)
                manager.skip_challenge(first.uid)
                self.app.processEvents()
                self.assertEqual(first.state, State.FAILED)
                self.assertEqual(window.captcha_panel.selected_uid(), second.uid)
                self.assertTrue(any(entry.uid == second.uid and entry.opened
                                    for entry in manager.captcha_queue()))
                window.captcha_panel.session.setPlainText("session=passed")
                window.captcha_panel.resume_button.click()
                self._wait(window, lambda: second.state == State.FINISHED,
                           label="the auto-opened head resume")
                self.assertEqual(Path(second.path).read_bytes(), PAYLOAD)
                self.assertEqual(third.state, State.CHALLENGE)
                self.assertEqual(len(manager.captcha_queue()), 1)

    def test_row_action_selects_the_entry_it_opened(self):
        with (tempfile.TemporaryDirectory() as tmp,
              LocalServer(PAYLOAD, challenge_path="/captcha.bin",
                          challenge_cookie="session=passed") as server,
              self._window(str(Path(tmp) / "downloads"),
                           Path(tmp) / "config") as (window, manager)):
            with mock.patch("jdlite.ui.mainwindow.QDesktopServices.openUrl",
                            return_value=True):
                package = manager.add_package("TwoCaptchas")
                first = manager.add_link(package, url=server.url("/captcha.bin"),
                                         name="first.bin", size=len(PAYLOAD))
                second = manager.add_link(package, url=server.url("/captcha.bin"),
                                          name="second.bin", size=len(PAYLOAD),
                                          skip_duplicates=False)
                self.assertIsNotNone(second)
                manager.start_all()
                self._wait(window,
                           lambda: len(manager.captcha_queue()) == 2,
                           label="two queued challenges")
                self.app.processEvents()
                # Raising the Log tab must not look like closing the dock.
                window.log_dock.raise_()
                self.app.processEvents()
                self.assertTrue(window.actions["captchas"].isChecked())
                window.captcha_dock.close()
                self.app.processEvents()
                self.assertFalse(window.actions["captchas"].isChecked())
                self.assertFalse(window._captcha_pinned)
                window._open_captcha(second.uid)
                self.app.processEvents()
                self.assertTrue(window.actions["captchas"].isChecked())
                self.assertEqual(window.captcha_panel.selected_uid(), second.uid)
                self.assertTrue(any(entry.uid == second.uid and entry.opened
                                    for entry in manager.captcha_queue()))
                # Import & resume must use the row the action targeted, not
                # the selection the queue refresh happened to preserve.
                window.captcha_panel.session.setPlainText("session=passed")
                window.captcha_panel.resume_button.click()
                self._wait(window, lambda: second.state == State.FINISHED,
                           label="the selected queued challenge")
                self.assertEqual(first.state, State.CHALLENGE)
                self.assertEqual(len(manager.captcha_queue()), 1)
                self.assertEqual(Path(second.path).read_bytes(), PAYLOAD)


if __name__ == "__main__":
    unittest.main()
