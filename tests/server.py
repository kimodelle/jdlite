"""Reusable local HTTP server for the test-suite (range, redirect, HTML page)."""
from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

#: A small Cloudflare-style interstitial accepted by the captcha recogniser.
CHALLENGE_PAGE = b"""<!doctype html>
<html><head><title>Just a moment...</title></head>
<body><script>window._cf_chl_opt={};</script>
<div id="challenge-form"><p>Verify you are human to continue.</p>
<div class="g-recaptcha"></div></div></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    payload: bytes = b""
    payloads: dict[str, bytes] = {}
    support_ranges: bool = True
    chunk_delay: float = 0.0
    page: bytes = b""
    pages: dict[str, bytes] = {}
    redirect_to: str = ""
    require_referer: str = ""
    require_cookie: str = ""
    required_headers: dict[str, str] = {}
    header_gate: str = ""
    seen_headers: dict[str, str] = {}
    all_headers: dict[str, str] = {}
    challenge_path: str = ""
    challenge_cookie: str = ""
    challenge_page: bytes = CHALLENGE_PAGE
    challenge_status: int = 403
    challenge_headers: dict[str, str] = {}
    challenge_mid_after: int | None = None
    challenge_mid_requests: int = 0
    challenge_seen_cookie: str = ""
    challenge_hits: int = 0
    seen_referer: str = ""
    seen_cookie: str = ""
    seen_user_agent: str = ""
    gate_failures: int = 0
    set_cookie: str = ""
    bytes_served: int = 0
    etag: str = '"v1"'
    last_modified: str = ""

    def log_message(self, *args):  # silence test output
        pass

    # ------------------------------------------------------------------ helpers
    def _range(self, payload: bytes):
        header = self.headers.get("Range")
        if not header or not header.startswith("bytes="):
            return None
        value = header.split("=", 1)[1]
        start_text, _, end_text = value.partition("-")
        start = int(start_text) if start_text else 0
        end = int(end_text) if end_text else len(payload) - 1
        end = min(end, len(payload) - 1)
        return start, end

    def _validators(self):
        if self.etag:
            self.send_header("ETag", self.etag)
        if self.last_modified:
            self.send_header("Last-Modified", self.last_modified)

    @staticmethod
    def _under(path: str, gate: str) -> bool:
        gate = gate.rstrip("/")
        return bool(gate) and (path == gate or path.startswith(gate + "/"))

    def _content_type(self, path: str) -> str:
        suffix = path.lower().rsplit(".", 1)[-1]
        return {
            "m3u8": "application/vnd.apple.mpegurl",
            "mpd": "application/dash+xml",
            "ts": "video/mp2t",
            "m4s": "video/iso.segment",
            "mp4": "video/mp4",
            "webm": "video/webm",
            "m4a": "audio/mp4",
        }.get(suffix, "application/octet-stream")

    def _send_challenge(self, body: bool) -> None:
        type(self).challenge_hits += 1
        type(self).challenge_seen_cookie = self.headers.get("Cookie") or ""
        page = type(self).challenge_page
        self.send_response(type(self).challenge_status)
        for name, value in type(self).challenge_headers.items():
            self.send_header(str(name), str(value))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        if body:
            self.wfile.write(page)

    def _send_file(self, body: bool, *, honour_range: bool = True, slow: bool = False):
        type(self).seen_user_agent = self.headers.get("User-Agent") or ""
        path = urlsplit(self.path).path
        if type(self).challenge_path and self._under(path, type(self).challenge_path):
            cookie = self.headers.get("Cookie") or ""
            type(self).challenge_seen_cookie = cookie
            if type(self).challenge_cookie not in cookie:
                self._send_challenge(body)
                return
        mid_after = type(self).challenge_mid_after
        if mid_after is not None:
            # Simulate a server that reveals a good range probe, then switches
            # to an HTML interstitial until the imported session cookie arrives.
            cookie = self.headers.get("Cookie") or ""
            if (type(self).challenge_mid_requests >= mid_after
                    and type(self).challenge_cookie not in cookie):
                self._send_challenge(body)
                return
            type(self).challenge_mid_requests += 1
        if type(self).header_gate and self._under(path, type(self).header_gate):
            for name in type(self).required_headers:
                type(self).seen_headers[name] = self.headers.get(name) or ""
            if any(self.headers.get(name) != value
                   for name, value in type(self).required_headers.items()):
                type(self).gate_failures += 1
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if type(self).require_referer and self._under(path, type(self).require_referer):
            type(self).seen_referer = self.headers.get("Referer") or ""
            if not type(self).seen_referer:
                type(self).gate_failures += 1
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if type(self).require_cookie and self._under(path, type(self).require_cookie):
            type(self).seen_cookie = self.headers.get("Cookie") or ""
            if not type(self).seen_cookie:
                type(self).gate_failures += 1
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        payload = type(self).payloads.get(path, self.payload)
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/file.bin")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/echo":
            body = (self.headers.get("Authorization") or "").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/redirect-away" and self.redirect_to:
            self.send_response(302)
            self.send_header("Location", self.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/missing":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        page = type(self).pages.get(path)
        if page is None and path == "/page":
            page = self.page
        if page is not None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if type(self).set_cookie:
                self.send_header("Set-Cookie", type(self).set_cookie)
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            if body:
                self.wfile.write(page)
            return
        if path == "/disposition":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header(
                "Content-Disposition",
                "attachment; filename*=UTF-8''caf%C3%A9%20clip.mp4",
            )
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if body:
                self.wfile.write(payload)
            return

        honour = honour_range and self.support_ranges and path != "/norange.bin"
        byte_range = self._range(payload) if honour else None
        if byte_range and byte_range[0] >= len(payload):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(payload)}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if byte_range:
            start, end = byte_range
            chunk = payload[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Accept-Ranges", "bytes")
            self._validators()
            self.end_headers()
            if body:
                self._write(chunk, slow)
            return
        self.send_response(200)
        self.send_header("Content-Type", self._content_type(path))
        self.send_header("Content-Length", str(len(payload)))
        if self.support_ranges:
            self.send_header("Accept-Ranges", "bytes")
        self._validators()
        self.end_headers()
        if body:
            self._write(payload, slow)

    def _write(self, data: bytes, slow: bool):
        try:
            if not slow:
                self.wfile.write(data)
                type(self).bytes_served += len(data)
                return
            block = 32 * 1024
            for offset in range(0, len(data), block):
                chunk = data[offset:offset + block]
                self.wfile.write(chunk)
                self.wfile.flush()
                type(self).bytes_served += len(chunk)
                time.sleep(self.chunk_delay)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the engine paused or aborted the transfer on purpose

    def do_HEAD(self):  # noqa: N802
        type(self).all_headers = {str(name): str(value)
                                  for name, value in self.headers.items()}
        self._send_file(body=False)

    def do_GET(self):  # noqa: N802
        type(self).all_headers = {str(name): str(value)
                                  for name, value in self.headers.items()}
        path = urlsplit(self.path).path
        self._send_file(body=True, slow=path == "/slow.bin")


class LocalServer:
    def __init__(self, payload: bytes, *, payloads: dict[str, bytes] | None = None,
                 support_ranges: bool = True,
                 chunk_delay: float = 0.0, page: bytes = b"",
                 pages: dict[str, bytes] | None = None,
                 redirect_to: str = "", require_referer: str = "",
                 require_cookie: str = "", set_cookie: str = "",
                 required_headers: dict[str, str] | None = None,
                 header_gate: str = "",
                 challenge_path: str = "", challenge_cookie: str = "",
                 challenge_page: bytes = CHALLENGE_PAGE,
                 challenge_status: int = 403,
                 challenge_headers: dict[str, str] | None = None,
                 challenge_mid_after: int | None = None,
                 etag: str = '"v1"', last_modified: str = "") -> None:
        handler = type("Handler", (_Handler,), {
            "payload": payload,
            "payloads": dict(payloads or {}),
            "support_ranges": support_ranges,
            "chunk_delay": chunk_delay,
            "page": page,
            "pages": dict(pages or {}),
            "redirect_to": redirect_to,
            "require_referer": require_referer,
            "require_cookie": require_cookie,
            "required_headers": dict(required_headers or {}),
            "header_gate": header_gate,
            "seen_headers": {},
            "all_headers": {},
            "challenge_path": challenge_path,
            "challenge_cookie": challenge_cookie,
            "challenge_page": challenge_page,
            "challenge_status": challenge_status,
            "challenge_headers": dict(challenge_headers or {}),
            "challenge_mid_after": challenge_mid_after,
            "challenge_mid_requests": 0,
            "challenge_seen_cookie": "",
            "challenge_hits": 0,
            "set_cookie": set_cookie,
            "seen_referer": "",
            "seen_cookie": "",
            "gate_failures": 0,
            "bytes_served": 0,
            "etag": etag,
            "last_modified": last_modified,
        })
        self.handler = handler
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def last_user_agent(self) -> str:
        return self.handler.seen_user_agent

    def last_headers(self) -> dict[str, str]:
        """Values seen for the header-gate names on the last gated request."""
        return dict(self.handler.seen_headers)

    def last_all_headers(self) -> dict[str, str]:
        """All headers seen on the last HEAD or GET request."""
        return dict(self.handler.all_headers)

    def served(self) -> int:
        """Bytes actually written to clients by this server instance."""
        return self.handler.bytes_served

    def challenge_hits(self) -> int:
        """Challenge responses served by this instance."""
        return self.handler.challenge_hits

    def last_challenge_cookie(self) -> str:
        """Cookie header seen on the last challenge-protected request."""
        return self.handler.challenge_seen_cookie

    @property
    def base(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}"

    def url(self, path: str) -> str:
        return self.base + path

    def __enter__(self) -> "LocalServer":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self.httpd.shutdown()
        self.httpd.server_close()
        return False
