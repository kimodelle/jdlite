from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

# Isolate every XDG path before the application modules resolve them.
_TMP = Path(tempfile.mkdtemp(prefix="jdlite-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(_TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(_TMP / "cache"))
os.environ.setdefault("XDG_DATA_HOME", str(_TMP / "data"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from jdlite import libarchive, net  # noqa: E402
from jdlite.archive import (  # noqa: E402
    _seven_zip,
    archive_suffix,
    extract_archive,
    is_archive,
    missing_tool_packages,
    rar_tool_installed,
)
from jdlite.config import Settings  # noqa: E402
from jdlite.engines import JobError, JobOptions, JobStopped  # noqa: E402
from jdlite.extractor import (  # noqa: E402
    crawl_html,
    extract_urls_from_text,
    normalize_url,
)
from jdlite.engine_http import HttpJob  # noqa: E402
from jdlite.models import Link, Package, State  # noqa: E402
from jdlite.scheduler import Task  # noqa: E402

from server import LocalServer  # noqa: E402

PAYLOAD = bytes(range(256)) * 4096  # 1 MiB of non-repeating-ish data
PAYLOAD += b"jdlite-test-payload"
PAYLOAD_HASH = hashlib.sha256(PAYLOAD).hexdigest()

#: Enough to split into two real segments (MIN_SEGMENT is 1 MiB).
BIG_PAYLOAD = PAYLOAD * 2 + b"resume-integrity"
BIG_HASH = hashlib.sha256(BIG_PAYLOAD).hexdigest()

#: Same size as BIG_PAYLOAD but different content, to play a changed remote file.
CHANGED_PAYLOAD = b"Z" * 4096 + BIG_PAYLOAD[4096:]
CHANGED_HASH = hashlib.sha256(CHANGED_PAYLOAD).hexdigest()


def sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class NetHelpersTest(unittest.TestCase):
    def test_format_size(self):
        self.assertEqual(net.format_size(None), "?")
        self.assertEqual(net.format_size(512), "512 B")
        self.assertEqual(net.format_size(2048), "2.00 KiB")
        self.assertEqual(net.format_size(5 * 1024 * 1024), "5.00 MiB")

    def test_sanitize_filename(self):
        self.assertEqual(net.sanitize_filename("../etc/passwd"), "_etc_passwd")
        self.assertEqual(net.sanitize_filename("a:b*c?.mp4"), "a_b_c_.mp4")
        self.assertEqual(net.sanitize_filename("   "), "download")
        self.assertEqual(net.sanitize_filename("*"), "_")

    def test_unique_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "file.bin"
            base.write_bytes(b"x")
            self.assertEqual(net.unique_path(base).name, "file (1).bin")
            self.assertEqual(
                net.unique_path(base, {str(base), str(base.with_name("file (1).bin"))}).name,
                "file (2).bin",
            )

    def test_filename_from_headers(self):
        class Headers(dict):
            def get_all(self, name):
                return None

        headers = Headers({"Content-Disposition": 'attachment; filename="report final.pdf"'})
        self.assertEqual(net.filename_from_headers(headers, "http://x/y"), "report final.pdf")
        headers = Headers({"Content-Disposition": "attachment; filename*=UTF-8''caf%C3%A9.mp4"})
        self.assertEqual(net.filename_from_headers(headers, "http://x/y"), "café.mp4")
        self.assertEqual(net.filename_from_headers(Headers(), "http://x/a%20b.bin"), "a b.bin")

    def test_nameless_ts_video_uses_the_package_folder_name(self):
        self.assertEqual(
            net.ts_source_output_name("ts", "Holiday Clip",
                                      content_type="video/mp2t"),
            "Holiday Clip.ts")
        self.assertEqual(
            net.ts_source_output_name("TS.mp4", "Holiday Clip"),
            "Holiday Clip.mp4")
        self.assertEqual(
            net.ts_source_output_name("ts", "Holiday Clip", folder="Season 1",
                                      content_type="video/mp2t"),
            "Season 1.ts")
        # A player can expose a bare /ts with a generic range response; the
        # nameless source still takes the folder name and awaits its real ext.
        self.assertEqual(
            net.ts_source_output_name("ts", "Holiday Clip",
                                      content_type="application/octet-stream"),
            "Holiday Clip")
        self.assertEqual(net.ts_source_output_name("ts", "Holiday Clip"),
                         "Holiday Clip")
        # Only the exact nameless source is special; real names stay intact.
        self.assertEqual(net.ts_source_output_name("clip.ts", "Holiday Clip"),
                         "clip.ts")
        self.assertEqual(net.ts_source_output_name("tsunami.mp4", "Holiday Clip"),
                         "tsunami.mp4")
        self.assertEqual(net.ts_source_output_name("ts.mp3", "Holiday Clip"),
                         "ts.mp3")
        self.assertEqual(net.ts_source_output_name("ts", "Holiday Clip",
                                                   content_type="audio/mpeg"),
                         "ts")

    def test_limiter_blocks(self):
        limiter = net.RateLimiter(200 * 1024)
        started = time.monotonic()
        self.assertTrue(limiter.consume(100 * 1024))
        elapsed = time.monotonic() - started
        self.assertGreater(elapsed, 0.25)
        self.assertLess(elapsed, 2.0)

    def test_limiter_unlimited_and_stop(self):
        limiter = net.RateLimiter(0)
        started = time.monotonic()
        self.assertTrue(limiter.consume(10 * 1024 * 1024))
        self.assertLess(time.monotonic() - started, 0.1)

        slow = net.RateLimiter(64 * 1024)
        stop = threading.Event()
        threading.Timer(0.1, stop.set).start()
        started = time.monotonic()
        self.assertFalse(slow.consume(4 * 1024 * 1024, stop))
        self.assertLess(time.monotonic() - started, 2.0)


class ProbeTest(unittest.TestCase):
    def test_probe_range_and_filename(self):
        with LocalServer(PAYLOAD) as server:
            probe = net.probe_url(server.url("/file.bin"))
            self.assertIn(probe.status, (200, 206))
            self.assertEqual(probe.size, len(PAYLOAD))
            self.assertTrue(probe.ranges)
            self.assertEqual(probe.filename, "file.bin")

            named = net.probe_url(server.url("/disposition"))
            self.assertEqual(named.filename, "café clip.mp4")
            self.assertIn("video/mp4", named.content_type)

            missing = net.probe_url(server.url("/missing"))
            self.assertFalse(missing.online)
            self.assertEqual(missing.status, 404)

    def test_probe_without_ranges(self):
        with LocalServer(PAYLOAD, support_ranges=False) as server:
            probe = net.probe_url(server.url("/file.bin"))
            self.assertEqual(probe.size, len(PAYLOAD))
            self.assertFalse(probe.ranges)

    def test_probe_empty_file_is_online(self):
        with LocalServer(b"") as server:
            probe = net.probe_url(server.url("/empty.bin"))
            self.assertTrue(probe.online)
            self.assertEqual(probe.status, 200)
            self.assertEqual(probe.size, 0)
            self.assertFalse(probe.ranges)
            self.assertEqual(probe.error, "")

    def test_invalid_port_is_reported_not_raised(self):
        for url in ("http://127.0.0.1:notaport/file",
                    "http://127.0.0.1:99999/file",
                    "http://[::1/file"):
            with self.subTest(url=url):
                probe = net.probe_url(url, timeout=1)
                self.assertFalse(probe.online)
                self.assertTrue(probe.error)
                with self.assertRaises(net.HttpError):
                    net.http_open(url, timeout=1).close()

    def test_malformed_redirect_is_reported_not_raised(self):
        with LocalServer(PAYLOAD, redirect_to="http://[::1") as server:
            with self.assertRaises(net.HttpError):
                net.http_open(server.url("/redirect-away"), timeout=2).close()
            probe = net.probe_url(server.url("/redirect-away"), timeout=2)
            self.assertFalse(probe.online)
            self.assertIn("invalid redirect", probe.error)

    def test_invalid_proxy_is_reported_not_raised(self):
        probe = net.probe_url("http://127.0.0.1:9/file", timeout=1,
                              proxy="http://127.0.0.1:notaport")
        self.assertFalse(probe.online)
        self.assertIn("invalid proxy", probe.error)
        with self.assertRaises(net.HttpError):
            net.http_open("http://127.0.0.1:9/file", timeout=1,
                          proxy="http://127.0.0.1:notaport").close()
        for proxy in ("socks5://127.0.0.1:1080", "http://", "http://:8080"):
            with self.subTest(proxy=proxy):
                with self.assertRaises(net.HttpError):
                    net.http_open("http://127.0.0.1:9/file", timeout=1,
                                  proxy=proxy).close()


class HttpJobTest(unittest.TestCase):
    def _job(self, url, dest: Path, chunks: int = 4, limiter=None, **kwargs) -> HttpJob:
        settings = Settings(download_dir=str(dest.parent))
        options = JobOptions(
            dest=dest,
            chunks=chunks,
            retries=1,
            timeout=10,
            speed_limit=0,
            user_agent=settings.user_agent,
        )
        events: list[tuple] = []
        job = HttpJob(url, options, limiter=limiter or net.RateLimiter(0),
                      emit=lambda kind, **payload: events.append((kind, payload)),
                      **kwargs)
        job.events = events
        return job

    def test_multi_connection_download(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            dest = Path(tmp) / "file.bin"
            job = self._job(server.url("/file.bin"), dest, chunks=4)
            result = job.run()
            self.assertEqual(Path(result.path).read_bytes(), PAYLOAD)
            self.assertEqual(sha(dest), PAYLOAD_HASH)
            self.assertFalse((Path(str(dest) + ".part")).exists())
            self.assertTrue(any(kind == "progress" for kind, _ in job.events))

    def test_single_stream_no_ranges(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD, support_ranges=False) as server:
            dest = Path(tmp) / "norange.bin"
            job = self._job(server.url("/norange.bin"), dest, chunks=4)
            job.run()
            self.assertEqual(sha(dest), PAYLOAD_HASH)

    def test_connection_count_tracks_live_segment_workers(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(BIG_PAYLOAD) as server:
            dest = Path(tmp) / "counted.bin"
            job = self._job(server.url("/file.bin"), dest, chunks=2)
            job.run()
            counts = [int(payload.get("connections") or 0)
                      for kind, payload in job.events if kind == "connections"]
            self.assertEqual(counts[0], 2)
            self.assertEqual(counts[-1], 0)
            self.assertEqual(counts, sorted(counts, reverse=True), counts)
            self.assertTrue(all("connections" not in payload
                                for kind, payload in job.events if kind == "progress"))
            self.assertEqual(job.connections, 0)

    def test_single_stream_reports_one_connection(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD, support_ranges=False) as server:
            dest = Path(tmp) / "streamed.bin"
            job = self._job(server.url("/file.bin"), dest, chunks=4)
            job.run()
            counts = [int(payload.get("connections") or 0)
                      for kind, payload in job.events if kind == "connections"]
            self.assertEqual(counts, [1, 0])
            self.assertTrue(all("connections" not in payload
                                for kind, payload in job.events if kind == "progress"))
            self.assertEqual(job.connections, 0)

    def test_empty_file_download(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(b"") as server:
            dest = Path(tmp) / "empty.bin"
            job = self._job(server.url("/empty.bin"), dest, chunks=4)
            result = job.run()
            self.assertEqual(Path(result.path), dest)
            self.assertEqual(dest.read_bytes(), b"")
            self.assertFalse((Path(str(dest) + ".part")).exists())

    def test_redirect(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            dest = Path(tmp) / "redirect.bin"
            job = self._job(server.url("/redirect"), dest)
            job.run()
            self.assertEqual(sha(dest), PAYLOAD_HASH)

    def test_missing_file_raises(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            dest = Path(tmp) / "missing.bin"
            job = self._job(server.url("/missing"), dest)
            with self.assertRaises(JobError):
                job.run()
            self.assertFalse(dest.exists())

    def test_pause_then_resume(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD, chunk_delay=0.01) as server:
            dest = Path(tmp) / "resume.bin"
            part = Path(str(dest) + ".part")
            job = self._job(server.url("/slow.bin"), dest, chunks=1)
            thread = threading.Thread(target=lambda: self._swallow(job))
            thread.start()
            deadline = time.time() + 10
            while time.time() < deadline:
                if part.exists() and part.stat().st_size > 0:
                    break
                time.sleep(0.02)
            job.request_stop(pause=True)
            thread.join(timeout=20)
            self.assertFalse(dest.exists())
            self.assertTrue(part.exists())
            partial = part.stat().st_size
            self.assertGreater(partial, 0, "pausing must keep the downloaded bytes")

            resumed = self._job(server.url("/slow.bin"), dest, chunks=1)
            resumed.run()
            self.assertEqual(sha(dest), PAYLOAD_HASH)
            self.assertGreaterEqual(partial, 0)

    @staticmethod
    def _swallow(job):
        try:
            job.run()
        except JobError:
            pass

    def test_existing_identical_file_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            dest = Path(tmp) / "same.bin"
            dest.write_bytes(PAYLOAD)
            job = self._job(server.url("/file.bin"), dest, chunks=1)
            result = job.run()
            self.assertEqual(Path(result.path), dest)
            self.assertEqual(dest.read_bytes(), PAYLOAD)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["same.bin"])

    def test_existing_same_size_different_file_is_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            dest = Path(tmp) / "other.bin"
            stale = b"X" * len(PAYLOAD)
            dest.write_bytes(stale)
            job = self._job(server.url("/file.bin"), dest, chunks=1)
            result = job.run()
            new_path = Path(result.path)
            self.assertNotEqual(new_path, dest,
                                "a same-size different file must not be kept silently")
            self.assertEqual(new_path.read_bytes(), PAYLOAD)
            self.assertEqual(dest.read_bytes(), stale, "the existing file must be kept")
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()),
                             ["other (1).bin", "other.bin"])

    def test_duplicate_comparison_is_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "cache.bin"
            dest.write_bytes(PAYLOAD)
            stamp = 1_700_000_000
            os.utime(dest, (stamp, stamp))
            job = self._job("http://example.invalid/file.bin", dest, chunks=1)
            part = Path(str(dest) + ".part")
            part.write_bytes(PAYLOAD)
            os.utime(part, (stamp, stamp))
            first = job._finalise(len(PAYLOAD))
            self.assertEqual(Path(first.path), dest)

            # Same part path, same size, same mtime: a cache keyed by stat data
            # would answer with the previous verdict without reading the bytes.
            stale = b"Y" * len(PAYLOAD)
            part.write_bytes(stale)
            os.utime(part, (stamp, stamp))
            second = job._finalise(len(PAYLOAD))
            new_path = Path(second.path)
            self.assertNotEqual(new_path, dest,
                                "the comparison must read the bytes every time")
            self.assertEqual(new_path.read_bytes(), stale)
            self.assertEqual(dest.read_bytes(), PAYLOAD)

    def test_server_ignoring_ranges_falls_back(self):
        # Range support advertised but not honoured: engine must restart cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            server = LocalServer(PAYLOAD, support_ranges=False)
            with server:
                dest = Path(tmp) / "fallback.bin"
                job = self._job(server.url("/file.bin"), dest, chunks=4)
                job.run()
                self.assertEqual(sha(dest), PAYLOAD_HASH)


class ExtractorTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_url("example.com/a.txt"), "https://example.com/a.txt")
        self.assertEqual(normalize_url('"https://example.com/x?y=1#frag"'),
                         "https://example.com/x?y=1")
        self.assertIsNone(normalize_url("not a url"))
        self.assertIsNone(normalize_url("magnet:?xt=urn:btih:abc"))

    def test_dotless_hosts_are_valid(self):
        self.assertEqual(normalize_url("http://localhost:8080/file.bin"),
                         "http://localhost:8080/file.bin")
        self.assertEqual(normalize_url("http://nas/file.bin"), "http://nas/file.bin")
        self.assertEqual(extract_urls_from_text("get http://localhost:9000/x.zip now"),
                         ["http://localhost:9000/x.zip"])

    def test_extract_from_text(self):
        text = """
        # container
        https://example.com/a.mkv
        http://example.com/b.zip?token=1
        <a href="https://example.com/c.mp3">c</a>
        """
        urls = extract_urls_from_text(text)
        self.assertIn("https://example.com/a.mkv", urls)
        self.assertIn("http://example.com/b.zip?token=1", urls)
        self.assertIn("https://example.com/c.mp3", urls)

    def test_crawl_html(self):
        html = """
        <html><head><title>My Show</title>
        <base href="https://cdn.example.com/media/"></head>
        <body>
          <a href="/video/one.mp4">one</a>
          <video src="two.webm"></video>
          <source src="three.m3u8">
          <img data-src="poster.jpg">
          <a href="/about.html">about</a>
          <script>var f = "https:\\/\\/cdn.example.com\\/four.mkv";</script>
        </body></html>
        """
        title, links = crawl_html(html, "https://example.com/page", allow_all=False)
        self.assertEqual(title, "My Show")
        self.assertIn("https://cdn.example.com/video/one.mp4", links)
        self.assertIn("https://cdn.example.com/media/two.webm", links)
        self.assertIn("https://cdn.example.com/media/three.m3u8", links)
        self.assertIn("https://cdn.example.com/media/poster.jpg", links)
        self.assertNotIn("https://example.com/about.html", links)

    def test_crawl_html_player_configs(self):
        html = '''
        <html><head><title>Player</title>
        <script type="application/ld+json">
          {"@type":"VideoObject","contentUrl":"https:\\/\\/cdn.example.com\\/video\\/jsonld.mp4"}
        </script>
        <script>var player={file:"https:\\/\\/cdn.example.com\\/hls\\/master.m3u8",
                            dash:"\\/dash\\/manifest.mpd",
                            stream_url:"\\/stream\\/extensionless-json"};
          window.cfg={file:"/assets/app.js"};
          window.other={file:"/assets/app"};</script>
        </head><body>
          <video data-video-src="/stream/extensionless"></video>
          <div data-hls="https://cdn.example.com/live/index.m3u8"></div>
        </body></html>
        '''
        _, links = crawl_html(html, "https://example.com/watch/1", allow_all=False)
        self.assertIn("https://cdn.example.com/video/jsonld.mp4", links)
        self.assertIn("https://cdn.example.com/hls/master.m3u8", links)
        self.assertIn("https://example.com/dash/manifest.mpd", links)
        self.assertIn("https://example.com/stream/extensionless", links)
        self.assertIn("https://example.com/stream/extensionless-json", links)
        self.assertIn("https://cdn.example.com/live/index.m3u8", links)
        self.assertNotIn("https://example.com/assets/app.js", links)
        self.assertNotIn("https://example.com/assets/app", links)

    def test_crawl_html_ignores_malformed_player_urls(self):
        html = '<script>var player={file:"http://[::1"};</script>'
        title, links = crawl_html(html, "https://example.com/watch", allow_all=False)
        self.assertEqual(title, "")
        self.assertEqual(links, [])

    def test_crawl_all_links(self):
        html = '<a href="/notes.html">n</a><a href="/a.mp4">a</a>'
        _, links = crawl_html(html, "https://example.com/", allow_all=True)
        self.assertIn("https://example.com/notes.html", links)


class ArchiveTest(unittest.TestCase):
    def test_detection(self):
        self.assertTrue(is_archive("movie.mkv.zip"))
        self.assertTrue(is_archive("backup.TAR.GZ"))
        self.assertFalse(is_archive("movie.mkv"))
        self.assertEqual(archive_suffix(Path("a.tar.gz")), ".tar.gz")

    def test_first_volume(self):
        from jdlite.archive import is_first_volume

        self.assertTrue(is_first_volume(Path("x.part1.rar")))
        self.assertFalse(is_first_volume(Path("x.part2.rar")))
        self.assertFalse(is_first_volume(Path("x.r00")))
        self.assertTrue(is_first_volume(Path("x.001")))
        self.assertFalse(is_first_volume(Path("x.002")))
        self.assertTrue(is_first_volume(Path("x.zip")))

    def test_set_names(self):
        from jdlite.archive import set_name, volume_key

        self.assertEqual(set_name(Path("show.part1.rar")), "show")
        self.assertEqual(set_name(Path("show.part012.rar")), "show")
        self.assertEqual(set_name(Path("show.r01")), "show")
        self.assertEqual(set_name(Path("show.7z.002")), "show")
        self.assertEqual(set_name(Path("show.001")), "show")
        self.assertEqual(set_name(Path("show.zip")), "show")
        self.assertEqual(volume_key(Path("show.part2.rar")),
                         volume_key(Path("show.part1.rar")))
        self.assertEqual(volume_key(Path("show.r00")), volume_key(Path("show.rar")))
        self.assertEqual(volume_key(Path("show.7z.001")),
                         volume_key(Path("show.7z.003")))
        self.assertNotEqual(volume_key(Path("show.part1.rar")),
                            volume_key(Path("other.part1.rar")))
        self.assertIsNone(volume_key(Path("show.zip")))

    @unittest.skipUnless(libarchive.available(), "system libarchive is not available")
    def test_a_set_extracts_into_a_folder_named_after_the_set(self):
        # libarchive identifies the format by content, so a ZIP named like the
        # first RAR volume exercises the set naming whether or not the external
        # tools are installed (unrar refuses it, libarchive reads the ZIP).
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "show.part1.rar"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("hello.txt", b"set")
            ok, message = extract_archive(archive)
            self.assertTrue(ok, message)
            self.assertTrue((Path(tmp) / "show" / "hello.txt").is_file())
            self.assertFalse((Path(tmp) / "show.part1").exists(),
                             "the output folder must be named after the set")

    def test_failed_extraction_removes_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "broken.7z"
            archive.write_bytes(b"this is not a 7z archive")
            ok, message = extract_archive(archive)
            self.assertFalse(ok)
            self.assertTrue(message)
            self.assertFalse((Path(tmp) / "broken").exists(),
                             "a failed extraction must not leave a target that blocks retries")

    def test_missing_volume_hint_names_the_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            # The manager extracts volume 1, so the hint must scan the folder
            # for the rest of the set instead of only counting up to the path.
            (Path(tmp) / "show.part1.rar").write_bytes(b"volume one")
            (Path(tmp) / "show.part3.rar").write_bytes(b"volume three")
            ok, message = extract_archive(Path(tmp) / "show.part1.rar")
            self.assertFalse(ok)
            self.assertIn("show.part2.rar is missing from the set", message)

    def test_volume_hint_keeps_the_names_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            # An uppercase set must not be reported as missing from itself.
            for part in (1, 2, 3):
                (Path(tmp) / f"Show.Part{part}.RAR").write_bytes(b"volume")
            ok, message = extract_archive(Path(tmp) / "Show.Part1.RAR")
            self.assertFalse(ok)
            self.assertNotIn("missing from the set", message)
            installed = rar_tool_installed()
            if installed:
                self.assertIn("missing or damaged", message)
            else:
                self.assertIn("needs unrar or 7zip", message)

    def test_old_style_set_hint_names_the_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "show.rar").write_bytes(b"volume one")
            (Path(tmp) / "show.r02").write_bytes(b"volume four")
            ok, message = extract_archive(Path(tmp) / "show.rar")
            self.assertFalse(ok)
            self.assertIn("show.r00 is missing from the set", message)

    def test_renamed_volumes_hint_names_the_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Collision-renamed downloads are one set; the gap keeps the suffix.
            (Path(tmp) / "show.part1 (1).rar").write_bytes(b"volume one")
            (Path(tmp) / "show.part3 (1).rar").write_bytes(b"volume three")
            ok, message = extract_archive(Path(tmp) / "show.part1 (1).rar")
            self.assertFalse(ok)
            self.assertIn("show.part2 (1).rar is missing from the set", message)

    def test_a_directory_named_like_a_volume_is_not_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "show.part1.rar").write_bytes(b"volume one")
            (Path(tmp) / "show.part2.rar").mkdir()
            (Path(tmp) / "show.part3.rar").write_bytes(b"volume three")
            ok, message = extract_archive(Path(tmp) / "show.part1.rar")
            self.assertFalse(ok)
            self.assertIn("show.part2.rar is missing from the set", message)

    def test_large_set_keeps_the_tool_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            for part in range(1, 202):
                (Path(tmp) / f"show.part{part}.rar").write_bytes(b"volume")
            ok, message = extract_archive(Path(tmp) / "show.part1.rar")
            self.assertFalse(ok)
            installed = rar_tool_installed()
            self.assertIn("missing or damaged" if installed else "needs unrar or 7zip",
                          message)
            self.assertNotIn("missing from the set", message)

    def test_zero_padded_gap_keeps_the_padding(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "show.part001.rar").write_bytes(b"volume one")
            (Path(tmp) / "show.part003.rar").write_bytes(b"volume three")
            ok, message = extract_archive(Path(tmp) / "show.part001.rar")
            self.assertFalse(ok)
            self.assertIn("show.part002.rar is missing from the set", message)

    def test_unpadded_gap_is_not_padded(self):
        with tempfile.TemporaryDirectory() as tmp:
            for part in (1, 2, 4, 5, 6, 7, 8, 9, 10):
                (Path(tmp) / f"show.part{part}.rar").write_bytes(b"volume")
            ok, message = extract_archive(Path(tmp) / "show.part1.rar")
            self.assertFalse(ok)
            self.assertIn("show.part3.rar is missing from the set", message)
            self.assertNotIn("show.part03.rar", message)

    def test_sparse_large_set_names_the_first_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "show.part1.rar").write_bytes(b"volume one")
            (Path(tmp) / "show.part301.rar").write_bytes(b"volume 301")
            ok, message = extract_archive(Path(tmp) / "show.part1.rar")
            self.assertFalse(ok)
            self.assertIn("show.part2.rar is missing from the set", message)

    def test_multi_volume_hint_depends_on_the_installed_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            for part in (1, 2):
                (Path(tmp) / f"show.part{part}.rar").write_bytes(b"volume")
            ok, message = extract_archive(Path(tmp) / "show.part1.rar")
            self.assertFalse(ok)
            installed = rar_tool_installed()
            if installed:
                self.assertIn("missing or damaged", message)
                self.assertNotIn("needs unrar or 7zip", message)
            else:
                self.assertIn("needs unrar or 7zip", message)

    def test_only_the_reduced_7za_build_is_not_a_rar_backend(self):
        from unittest import mock

        def which(name, *_args, **_kwargs):
            return "/usr/bin/7za" if name == "7za" else None

        with mock.patch("jdlite.archive.shutil.which", side_effect=which):
            self.assertEqual(_seven_zip(rar=True), "")
            self.assertIn("unrar", missing_tool_packages())
            self.assertNotIn("7zip", missing_tool_packages())
            with tempfile.TemporaryDirectory() as tmp:
                for part in (1, 2, 3):
                    (Path(tmp) / f"show.part{part}.rar").write_bytes(b"volume")
                ok, message = extract_archive(Path(tmp) / "show.part1.rar")
                self.assertFalse(ok)
                self.assertIn("needs unrar or 7zip", message)
                self.assertNotIn("missing or damaged", message)


DATA_DIR = Path(__file__).with_name("data")


class ExternalToolBackendTest(unittest.TestCase):
    """The unrar/7zip paths, run only where the tool is installed."""

    @unittest.skipUnless(rar_tool_installed(),
                         "no RAR-capable tool (unrar, 7z or 7zz) is installed")
    def test_multi_volume_rar_set_extracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            for part in (1, 2, 3):
                name = f"rar3-vols.part{part}.rar"
                (Path(tmp) / name).write_bytes((DATA_DIR / name).read_bytes())
            ok, message = extract_archive(Path(tmp) / "rar3-vols.part1.rar")
            self.assertTrue(ok, message)
            target = Path(tmp) / "rar3-vols" / "vols"
            expected = {
                "bigfile.txt":
                    "57613b4a0d18b31472c9abe90780dcaf834f4edf48e79008f027a99710cf3632",
                "smallfile.txt":
                    "6805973b24128edda3148235c77a7f7b5a7a9be6272bc882a6e030871b2b18d1",
            }
            for name, digest in expected.items():
                self.assertEqual(hashlib.sha256((target / name).read_bytes()).hexdigest(),
                                 digest, f"{name} did not extract intact")

    @unittest.skipUnless(rar_tool_installed(), "no RAR-capable tool is installed")
    def test_solid_rar_extracts_through_an_external_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "solid.rar"
            archive.write_bytes((DATA_DIR / "rar3-solid.rar").read_bytes())
            ok, message = extract_archive(archive)
            self.assertTrue(ok, message)
            target = Path(tmp) / "solid"
            self.assertEqual(sorted(path.name for path in target.iterdir()),
                             ["stest1.txt", "stest2.txt"])
            self.assertEqual((target / "stest1.txt").stat().st_size, 2048)
            self.assertEqual((target / "stest2.txt").stat().st_size, 2048)

    @unittest.skipUnless(_seven_zip(), "7-Zip is not installed")
    def test_split_7z_volumes_are_joined_and_extracted(self):
        seven = _seven_zip()
        payload = bytes(range(256)) * 700
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "payload"
            (source / "sub").mkdir(parents=True)
            (source / "one.bin").write_bytes(payload)
            (source / "sub" / "two.txt").write_text("split 7z payload\n")
            archive = Path(tmp) / "split.7z"
            subprocess.run([seven, "a", "-t7z", "-mx0", "-v64k", str(archive), "payload"],
                           cwd=tmp, check=True, capture_output=True)
            volumes = sorted(Path(tmp).glob("split.7z.*"))
            self.assertGreaterEqual(len(volumes), 3, "the payload did not span three volumes")
            ok, message = extract_archive(volumes[0])
            self.assertTrue(ok, message)
            extracted = Path(tmp) / "split" / "payload"
            self.assertEqual((extracted / "one.bin").read_bytes(), payload)
            self.assertEqual((extracted / "sub" / "two.txt").read_text(),
                             "split 7z payload\n")


class RealSetHintTest(unittest.TestCase):
    def test_a_real_set_names_the_missing_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            for part in (1, 3):
                name = f"rar3-vols.part{part}.rar"
                (Path(tmp) / name).write_bytes((DATA_DIR / name).read_bytes())
            ok, message = extract_archive(Path(tmp) / "rar3-vols.part1.rar")
            self.assertFalse(ok)
            self.assertIn("rar3-vols.part2.rar is missing from the set", message)
            if rar_tool_installed():
                # With a working tool the set, not a package, is at fault.
                self.assertNotIn("needs unrar or 7zip", message)


@unittest.skipUnless(libarchive.available(), "system libarchive is not available")
class LibarchiveBackendTest(unittest.TestCase):
    """The in-process RAR/7z backend, exercised with real archives."""

    def test_reports_version(self):
        self.assertTrue(libarchive.library_path())
        self.assertIn("libarchive", libarchive.version().lower())

    def test_extracts_7z_through_the_app_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "sample.7z"
            archive.write_bytes((DATA_DIR / "sample.7z").read_bytes())
            ok, message = extract_archive(archive)
            self.assertTrue(ok, message)
            target = Path(tmp) / "sample"
            self.assertEqual((target / "hello.txt").read_text(), "hello from 7z\n")
            self.assertEqual((target / "sub" / "nested.txt").read_text(),
                             "nested payload\n")

    def test_extracts_rar_through_the_app_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "sample.rar"
            archive.write_bytes((DATA_DIR / "rar5-crc.rar").read_bytes())
            ok, message = extract_archive(archive)
            self.assertTrue(ok, message)
            target = Path(tmp) / "sample"
            self.assertEqual(sorted(path.name for path in target.iterdir()),
                             ["stest1.txt", "stest2.txt"])

    def test_extracts_rar3_and_rar5(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "rar3"
            out.mkdir()
            ok, message = libarchive.extract(DATA_DIR / "rar3-subdirs.rar", out)
            self.assertTrue(ok, message)
            self.assertEqual((out / "sub" / "dir1" / "file1.txt").read_text(), "file1\n")
            self.assertEqual((out / "sub" / "with space" / "long fn.txt").read_text(),
                             "long fn\n")
            self.assertTrue((out / "sub" / "üȵĩöḋè" / "file.txt").is_file(),
                            "RAR Unicode names must be preserved")

            out = Path(tmp) / "rar5"
            out.mkdir()
            ok, message = libarchive.extract(DATA_DIR / "rar5-crc.rar", out)
            self.assertTrue(ok, message)
            self.assertEqual((out / "stest1.txt").stat().st_size, 2048)

    def test_solid_rar_reports_the_limitation(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "solid"
            out.mkdir()
            ok, message = libarchive.extract(DATA_DIR / "rar3-solid.rar", out)
            self.assertFalse(ok)
            self.assertIn("solid", message.lower())

    def test_hardlinks_inside_the_target_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "rar"
            out.mkdir()
            ok, message = libarchive.extract(DATA_DIR / "rar5-hlink.rar", out)
            self.assertTrue(ok, message)
            first = os.stat(out / "stest1.txt")
            for name in ("stest2.txt", "stest3.txt"):
                linked = os.stat(out / name)
                self.assertEqual(linked.st_ino, first.st_ino)
                self.assertEqual(linked.st_nlink, 3)

        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "links.tar"
            with tarfile.open(archive, "w") as handle:
                payload = b"hardlink payload"
                source = tarfile.TarInfo("a.txt")
                source.size = len(payload)
                handle.addfile(source, io.BytesIO(payload))
                link = tarfile.TarInfo("b.txt")
                link.type = tarfile.LNKTYPE
                link.linkname = "a.txt"
                handle.addfile(link)
            out = Path(tmp) / "tar"
            out.mkdir()
            ok, message = libarchive.extract(archive, out)
            self.assertTrue(ok, message)
            self.assertEqual(os.stat(out / "a.txt").st_ino,
                             os.stat(out / "b.txt").st_ino)

    def test_hardlink_escape_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside.txt"
            outside.write_text("keep")
            archive = Path(tmp) / "evil.tar"
            with tarfile.open(archive, "w") as handle:
                link = tarfile.TarInfo("stolen.txt")
                link.type = tarfile.LNKTYPE
                link.linkname = str(outside)
                handle.addfile(link)
            out = Path(tmp) / "out"
            out.mkdir()
            ok, message = libarchive.extract(archive, out)
            self.assertFalse(ok)
            self.assertIn("hardlink", message)
            self.assertEqual(outside.read_text(), "keep")
            self.assertFalse((out / "stolen.txt").exists())

    def test_hardlink_through_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside.txt"
            outside.write_text("keep")
            archive = Path(tmp) / "evil.tar"
            with tarfile.open(archive, "w") as handle:
                symlink = tarfile.TarInfo("link")
                symlink.type = tarfile.SYMTYPE
                symlink.linkname = str(outside)
                handle.addfile(symlink)
                link = tarfile.TarInfo("stolen.txt")
                link.type = tarfile.LNKTYPE
                link.linkname = "link"
                handle.addfile(link)
            out = Path(tmp) / "out"
            out.mkdir()
            ok, message = libarchive.extract(archive, out)
            self.assertFalse(ok)
            self.assertIn("hardlink", message)
            self.assertEqual(outside.read_text(), "keep")

    def test_multi_volume_rar_failure_explains_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "movie.part1.rar"
            archive.write_bytes(b"not a rar volume")
            ok, message = extract_archive(archive)
            self.assertFalse(ok)
            installed = rar_tool_installed()
            if installed:
                # The tool is present, so the hint must blame the archive.
                self.assertIn("missing or damaged", message)
            else:
                self.assertIn("multi-volume", message.lower())
                self.assertIn("unrar", message.lower())

    def test_extracts_into_symlinked_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "real"
            real.mkdir()
            link = base / "link"
            link.symlink_to(real, target_is_directory=True)
            ok, message = libarchive.extract(DATA_DIR / "sample.7z", link)
            self.assertTrue(ok, message)
            self.assertEqual((real / "hello.txt").read_text(), "hello from 7z\n")

            real_parent = base / "real_parent"
            real_parent.mkdir()
            parent = base / "parent"
            parent.symlink_to(real_parent, target_is_directory=True)
            ok, message = libarchive.extract(DATA_DIR / "sample.7z", parent / "nested")
            self.assertTrue(ok, message)
            self.assertEqual((real_parent / "nested" / "sub" / "nested.txt").read_text(),
                             "nested payload\n")

    def test_extracts_compressed_tar_archives(self):
        for mode, suffix in (("w:gz", ".tar.gz"), ("w:bz2", ".tar.bz2"),
                             ("w:xz", ".tar.xz")):
            with tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / f"data{suffix}"
                payload = b"tar payload"
                with tarfile.open(archive, mode) as handle:
                    info = tarfile.TarInfo("inside.txt")
                    info.size = len(payload)
                    handle.addfile(info, io.BytesIO(payload))
                ok, message = extract_archive(archive)
                self.assertTrue(ok, message)
                self.assertEqual((Path(tmp) / "data" / "inside.txt").read_bytes(), payload)

    @unittest.skipIf(rar_tool_installed(),
                     "an external RAR tool would extract the solid archive")
    def test_solid_rar_through_extract_archive_reports_and_cleans(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "solid.rar"
            archive.write_bytes((DATA_DIR / "rar3-solid.rar").read_bytes())
            ok, message = extract_archive(archive)
            self.assertFalse(ok)
            self.assertIn("solid", message.lower())
            self.assertFalse((Path(tmp) / "solid").exists(),
                             "a failed extraction must not leave a partial directory")

    def test_unsafe_paths_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "evil.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("../escape.txt", "payload")
            out = Path(tmp) / "out"
            out.mkdir()
            ok, message = libarchive.extract(archive, out)
            self.assertFalse(ok)
            self.assertIn("unsafe path", message)
            self.assertFalse((Path(tmp) / "escape.txt").exists(),
                             "archive entries must not escape the target directory")


class SchedulerTest(unittest.TestCase):
    def test_should_fire_once_per_day(self):
        task = Task(action="start", time="03:30")
        now = time.struct_time((2026, 12, 1, 3, 30, 0, 1, 335, 0))
        self.assertTrue(task.should_fire(now))
        task.mark_fired(now)
        self.assertFalse(task.should_fire(now))

    def test_weekend_filter(self):
        task = Task(action="start", time="10:00", days="weekends")
        saturday = time.struct_time((2026, 12, 5, 10, 0, 0, 5, 339, 0))
        monday = time.struct_time((2026, 12, 7, 10, 0, 0, 0, 341, 0))
        self.assertTrue(task.should_fire(saturday))
        self.assertFalse(task.should_fire(monday))


class FakeSecrets:
    """Stands in for secret-tool so keyring behaviour is testable."""

    def __init__(self, ok: bool = True) -> None:
        self.available = True
        self.ok = ok
        self.data: dict[str, str] = {}

    def store(self, key: str, value: str) -> bool:
        if not self.ok:
            return False
        self.data[key] = value
        return True

    def lookup(self, key: str) -> str:
        return self.data.get(key, "")

    def delete(self, key: str) -> None:
        self.data.pop(key, None)


class AccountStoreTest(unittest.TestCase):
    def test_host_matching_is_not_substring_matching(self):
        from jdlite.accounts import Account, AccountStore

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(Path(tmp) / "accounts.json")
            store.secrets = FakeSecrets()
            store.add(Account(host="example.com", username="u", password="p"))
            self.assertIsNotNone(store.for_host("example.com"))
            self.assertIsNotNone(store.for_host("http://cdn.example.com/a.bin"))
            self.assertIsNone(store.for_host("example.com.attacker.net"))
            self.assertIsNone(store.for_host("notexample.com"))
            self.assertIsNone(store.for_host("https://attacker.net/?u=https://example.com"))

    def test_password_is_kept_when_the_keyring_fails(self):
        from jdlite.accounts import Account, AccountStore

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            store = AccountStore(path)
            store.secrets = FakeSecrets(ok=False)
            store.add(Account(host="example.com", username="u", password="s3cret"))
            stored = json.loads(path.read_text())
            self.assertNotEqual(stored[0]["password"], "",
                                "a failing keyring must not erase the password")
            reloaded = AccountStore(path)
            reloaded.secrets = FakeSecrets(ok=False)
            reloaded.load()
            self.assertEqual(reloaded.accounts[0].password, "s3cret")

    def test_password_moves_to_a_working_keyring(self):
        from jdlite.accounts import Account, AccountStore

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            store = AccountStore(path)
            store.secrets = FakeSecrets()
            store.add(Account(host="example.com", username="u", password="s3cret"))
            self.assertEqual(json.loads(path.read_text())[0]["password"], "")
            reloaded = AccountStore(path)
            reloaded.secrets = store.secrets
            reloaded.load()
            self.assertEqual(reloaded.accounts[0].password, "s3cret")


class CookieStoreTest(unittest.TestCase):
    @staticmethod
    def _headers(value: str):
        class Headers(dict):
            def get_all(self, name):
                return [self[name]] if name in self else None

        return Headers({"Set-Cookie": value})

    def test_secure_path_and_domain_rules(self):
        jar = net.CookieStore()
        jar.update(self._headers("sid=secret; Secure; Path=/admin"),
                   "https://example.com/admin/login")
        self.assertEqual(jar.header_for("https://example.com/admin/x"), "sid=secret")
        self.assertEqual(jar.header_for("http://example.com/admin/x"), "",
                         "a Secure cookie must not go over plain HTTP")
        self.assertEqual(jar.header_for("https://example.com/other"), "",
                         "the Path attribute must be honoured")
        self.assertEqual(jar.header_for("https://example.com/administer"), "")
        self.assertEqual(jar.header_for("https://cdn.example.com/admin/x"), "",
                         "a host-only cookie stays with its host")
        jar.update(self._headers("pref=1; Domain=example.com; Path=/"),
                   "http://example.com/")
        self.assertEqual(jar.header_for("https://cdn.example.com/"), "pref=1")

    def test_expired_cookie_is_not_sent(self):
        jar = net.CookieStore()
        jar.update(self._headers("gone=1; Max-Age=0"), "https://example.com/")
        self.assertEqual(jar.header_for("https://example.com/"), "")

    def test_default_path_is_the_request_directory(self):
        jar = net.CookieStore()
        jar.update(self._headers("a=1"), "https://example.com/deep/page.html")
        self.assertEqual(jar.header_for("https://example.com/deep/other"), "a=1")
        self.assertEqual(jar.header_for("https://example.com/"), "")


class RedirectSecurityTest(unittest.TestCase):
    def test_explicit_cookie_survives_a_same_host_port_redirect(self):
        with LocalServer(b"ok", require_cookie="/file.bin") as target:
            with LocalServer(b"", redirect_to=target.url("/file.bin")) as source:
                with net.http_open(source.url("/redirect-away"),
                                   headers={"Cookie": "session=abc"}) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"ok")
                self.assertIn("session=abc", target.handler.seen_cookie)

    def test_authorization_is_not_forwarded_across_origins(self):
        with LocalServer(b"x") as target:
            with LocalServer(b"x", redirect_to=target.url("/echo")) as source:
                with net.http_open(target.url("/echo"),
                                   headers={"Authorization": "Basic abc"}) as response:
                    self.assertEqual(response.read().decode(), "Basic abc")
                with net.http_open(source.url("/redirect-away"),
                                   headers={"Authorization": "Basic abc"}) as response:
                    self.assertEqual(response.read().decode(), "",
                                     "credentials must not follow a cross-origin redirect")


class ResumeMetaTest(unittest.TestCase):
    def test_segment_metadata_is_written_while_running(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD, chunk_delay=0.2) as server:
            dest = Path(tmp) / "meta.bin"
            job = HttpJob(server.url("/slow.bin"),
                          JobOptions(dest=dest, chunks=2))

            def run() -> None:
                try:
                    job.run()
                except Exception:
                    pass

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            meta = Path(str(dest) + ".part.json")
            deadline = time.time() + 8
            while time.time() < deadline and not meta.exists():
                time.sleep(0.1)
            self.assertTrue(meta.exists(), "segment bookkeeping must survive a crash")
            data = json.loads(meta.read_text())
            self.assertEqual(data["size"], len(PAYLOAD))
            self.assertTrue(data["segments"])
            job.request_stop(pause=False)
            thread.join(timeout=10)

    def test_meta_write_failure_removes_its_temp_file(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "meta.bin"
            job = HttpJob("https://example.com/meta.bin",
                          JobOptions(dest=dest, chunks=2))
            job._segments = job._plan(8)
            job._size = 8
            job.part.write_bytes(b"x" * 8)
            temp = Path(str(dest) + ".part.json.tmp")
            with mock.patch("jdlite.engine_http.os.replace",
                            side_effect=OSError("disk full")):
                job._save_meta()
            self.assertFalse(temp.exists())
            self.assertFalse(Path(str(dest) + ".part.json").exists())

    def test_stale_meta_temp_is_removed_after_success(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            dest = Path(tmp) / "finished.bin"
            stale = Path(str(dest) + ".part.json.tmp")
            stale.write_bytes(b"")
            job = HttpJob(server.url("/file.bin"),
                          JobOptions(dest=dest, chunks=2))
            job.run()
            self.assertEqual(sha(dest), PAYLOAD_HASH)
            self.assertFalse(Path(str(dest) + ".part").exists())
            self.assertFalse(Path(str(dest) + ".part.json").exists())
            self.assertFalse(stale.exists())


class ResumeIntegrityTest(unittest.TestCase):
    """A stored segment map must never turn a damaged part into a "success"."""

    def _seed(self, server, dest: Path, claim: int | None = None, *,
              zeros: bool = False, truncate: bool = False,
              etag: str = '"v1"', last_modified: str = "") -> int:
        url = server.url("/file.bin")
        segments = HttpJob(url, JobOptions(dest=dest, chunks=2))._plan(len(BIG_PAYLOAD))
        first = segments[0]
        if claim is None:
            claim = first.length
        data = b"\x00" * claim if zeros else BIG_PAYLOAD[first.start:first.start + claim]
        part = bytearray(len(BIG_PAYLOAD))
        part[first.start:first.start + len(data)] = data
        raw = bytes(part)
        if truncate:
            raw = raw[: max(1, claim // 2)]
        Path(str(dest) + ".part").write_bytes(raw)
        meta = {
            "version": 2,
            "url": url,
            "size": len(BIG_PAYLOAD),
            "etag": etag,
            "last_modified": last_modified,
            "segments": [
                {"start": s.start, "end": s.end,
                 "done": claim if s.start == first.start else 0,
                 "digest": hashlib.sha256(
                     BIG_PAYLOAD[s.start:s.start + (claim if s.start == first.start else 0)]
                 ).hexdigest()}
                for s in segments
            ],
        }
        Path(str(dest) + ".part.json").write_text(json.dumps(meta))
        return first.length

    def _run(self, server, dest: Path):
        return HttpJob(server.url("/file.bin"),
                       JobOptions(dest=dest, chunks=2)).run()

    def test_truncated_part_is_rejected_and_redownloaded(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(BIG_PAYLOAD) as server:
            dest = Path(tmp) / "truncated.bin"
            self._seed(server, dest, truncate=True)
            before = server.served()
            self._run(server, dest)
            self.assertEqual(sha(dest), BIG_HASH)
            self.assertGreaterEqual(server.served() - before, len(BIG_PAYLOAD),
                                    "a truncated part must be downloaded again")

    def test_zero_filled_part_is_rejected_and_redownloaded(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(BIG_PAYLOAD) as server:
            dest = Path(tmp) / "holes.bin"
            self._seed(server, dest, zeros=True)
            before = server.served()
            self._run(server, dest)
            self.assertEqual(sha(dest), BIG_HASH)
            self.assertGreaterEqual(server.served() - before, len(BIG_PAYLOAD),
                                    "a hole-punched part must not be finalised")

    def test_healthy_part_resumes_without_refetching(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(BIG_PAYLOAD) as server:
            dest = Path(tmp) / "healthy.bin"
            first_len = self._seed(server, dest)
            before = server.served()
            self._run(server, dest)
            self.assertEqual(sha(dest), BIG_HASH)
            served = server.served() - before
            self.assertLess(served, len(BIG_PAYLOAD) * 3 // 4,
                            "completed ranges must not be requested again")
            self.assertGreaterEqual(served, len(BIG_PAYLOAD) - first_len)

    def test_etag_disappearing_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                BIG_PAYLOAD, etag="") as server:
            dest = Path(tmp) / "noetag.bin"
            self._seed(server, dest)  # the map stored an ETag the server no longer sends
            before = server.served()
            self._run(server, dest)
            self.assertEqual(sha(dest), BIG_HASH)
            self.assertGreaterEqual(server.served() - before, len(BIG_PAYLOAD))

    def test_pause_while_verifying_keeps_resume_data(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(BIG_PAYLOAD) as server:
            dest = Path(tmp) / "paused-verify.bin"
            self._seed(server, dest)
            job = HttpJob(server.url("/file.bin"), JobOptions(dest=dest, chunks=2))
            info = job._probe()
            planned = job._plan(info.size)
            job.request_stop(pause=True)
            with self.assertRaises(JobStopped):
                job._restore(planned, info)
            self.assertTrue(Path(str(dest) + ".part").exists())
            self.assertTrue(Path(str(dest) + ".part.json").exists())
            before = server.served()
            self._run(server, dest)
            self.assertEqual(sha(dest), BIG_HASH)
            self.assertLess(server.served() - before, len(BIG_PAYLOAD) * 3 // 4,
                            "the verified prefix must still resume")

    def test_remote_change_without_etag_is_detected(self):
        stamp = "Wed, 01 Jan 2025 00:00:00 GMT"
        later = "Thu, 02 Jan 2025 00:00:00 GMT"
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                CHANGED_PAYLOAD, etag="", last_modified=stamp) as server:
            dest = Path(tmp) / "changed.bin"
            self._seed(server, dest, etag="", last_modified=stamp)
            server.handler.last_modified = later
            before = server.served()
            self._run(server, dest)
            self.assertEqual(sha(dest), CHANGED_HASH,
                             "stale bytes must not be stitched to the new file")
            self.assertGreaterEqual(server.served() - before, len(CHANGED_PAYLOAD))


class ModelTest(unittest.TestCase):
    def test_roundtrip(self):
        package = Package(name="Test")
        from jdlite.models import Link

        link = Link(url="https://example.com/a.bin", name="a.bin", size=100, downloaded=40)
        package.links.append(link)
        clone = Package.from_dict(package.to_dict())
        self.assertEqual(clone.name, "Test")
        self.assertEqual(clone.links[0].uid, link.uid)
        self.assertAlmostEqual(clone.links[0].progress, 0.4)
        self.assertEqual(clone.links[0].state, State.QUEUED)


class ManagerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_download_queue(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            settings = Settings(download_dir=tmp)
            settings.max_concurrent = 2
            settings.chunks_per_file = 3
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            package = manager.add_package("Test Package")
            link = manager.add_link(package, url=server.url("/file.bin"), name="file.bin",
                                    size=len(PAYLOAD))
            self.assertIsNotNone(link)
            duplicate = manager.add_link(package, url=server.url("/file.bin"), name="file.bin")
            self.assertIsNone(duplicate, "duplicate links are skipped")
            manager.start_all()
            deadline = time.time() + 20
            while time.time() < deadline:
                manager.tick()
                if manager.lookup(link.uid)[1].state == State.FINISHED:
                    break
                time.sleep(0.05)
            finished = manager.lookup(link.uid)[1]
            self.assertEqual(finished.state, State.FINISHED, finished.error)
            self.assertTrue(Path(finished.path).exists())
            self.assertEqual(sha(Path(finished.path)), PAYLOAD_HASH)
            manager.shutdown()

            # Restart: the finished link is remembered and not re-downloaded.
            manager2 = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                       StatsTracker())
            self.assertEqual(len(manager2.packages), 1)
            restored = manager2.iter_links().__next__()[1]
            self.assertEqual(restored.state, State.FINISHED)
            manager2.shutdown()

    def test_discovered_ts_source_uses_package_folder_name(self):
        from unittest.mock import patch

        from jdlite.accounts import AccountStore
        from jdlite.extractor import Candidate
        from jdlite.grabber import LinkGrabber
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            settings = Settings(download_dir=tmp)
            grabber = LinkGrabber(settings, AccountStore(Path(tmp) / "accounts.json"))
            candidate = Candidate.make(server.url("/ts"), name="ts",
                                       meta={"content_type": "video/mp2t"})
            try:
                grabber._events.put(("package", {
                    "key": "page", "name": "Holiday Clip", "run": 0,
                }))
                grabber._events.put(("link", {
                    "key": "page", "candidate": candidate, "run": 0,
                }))
                grabber._drain()
                self.assertEqual(grabber.packages[0].links[0].name, "Holiday Clip.ts",
                                 "the grabber must show the folder-based name")

                with patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
                    manager = DownloadManager(
                        settings, AccountStore(Path(tmp) / "accounts.json"),
                        StatsTracker())
                    try:
                        items = grabber.selected_items(
                            {grabber.packages[0].links[0].uid})
                        _package, added, uids = manager.add_from_grab(
                            "Holiday Clip", items)
                        self.assertEqual(added, 1)
                        link = manager.lookup(uids[0])[1]
                        self.assertEqual(link.name, "Holiday Clip.ts")
                        self.assertEqual(
                            Path(link.path),
                            Path(tmp) / "Holiday Clip" / "Holiday Clip.ts")

                        manager.start_links(uids)
                        deadline = time.time() + 20
                        while time.time() < deadline:
                            manager.tick()
                            if link.state in (State.FINISHED, State.FAILED):
                                break
                            time.sleep(0.03)
                        self.assertEqual(link.state, State.FINISHED, link.error)
                        self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
                    finally:
                        manager.shutdown()
            finally:
                grabber.stop()

    def test_explicit_ts_video_discovery_uses_package_folder_name(self):
        from unittest.mock import patch

        from jdlite.accounts import AccountStore
        from jdlite.extractor import Analyzer
        from jdlite.grabber import LinkGrabber
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        page_title = "Holiday Clip"
        page = (f'<html><head><title>{page_title}</title></head><body>'
                f'<video src="/ts"></video></body></html>').encode()
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD, page=page) as server:
            fake = Path(tmp) / "yt-dlp"
            fake.write_text('''#!/usr/bin/env python3
import sys
args = sys.argv[1:]
dest = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
with open(dest, "wb") as handle:
    handle.write(b"media")
''', encoding="utf-8")
            fake.chmod(0o755)
            settings = Settings(download_dir=tmp, ytdlp_path=str(fake))
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(settings, AccountStore(Path(tmp) / "accounts.json"),
                                lambda kind, **payload: events.append((kind, payload)))
            analyzer.run([server.url("/page")])
            package_event = next(payload for kind, payload in events
                                 if kind == "package"
                                 and payload.get("name") == page_title)
            scraped_name = str(package_event["name"])
            self.assertEqual(scraped_name, page_title)
            candidate = next(payload["candidate"] for kind, payload in events
                             if kind == "link")
            self.assertEqual(candidate.name, "ts")
            self.assertEqual(candidate.engine, "ytdlp")
            self.assertEqual(candidate.meta.get("content_type"),
                             "application/octet-stream",
                             "the local range response is intentionally generic")

            grabber = LinkGrabber(settings, AccountStore(Path(tmp) / "accounts.json"))
            try:
                grabber._events.put(("package", {
                    **package_event, "run": 0,
                }))
                grabber._events.put(("link", {
                    "key": package_event["key"], "candidate": candidate, "run": 0,
                }))
                grabber._drain()
                grabbed = grabber.packages[0].links[0]
                self.assertEqual(grabber.packages[0].name, scraped_name)
                self.assertEqual(grabbed.name, scraped_name,
                                 "the ts source must adopt the scraped folder name")

                with patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
                    manager = DownloadManager(
                        settings, AccountStore(Path(tmp) / "accounts.json"),
                        StatsTracker())
                    try:
                        _package, added, uids = manager.add_from_grab(
                            scraped_name, grabber.selected_items({grabbed.uid}))
                        self.assertEqual(added, 1)
                        link = manager.lookup(uids[0])[1]
                        self.assertEqual(link.name, scraped_name)
                        self.assertEqual(
                            Path(link.path),
                            Path(tmp) / scraped_name / scraped_name)

                        manager.start_links(uids)
                        deadline = time.time() + 20
                        while time.time() < deadline:
                            manager.tick()
                            if link.state in (State.FINISHED, State.FAILED):
                                break
                            time.sleep(0.03)
                        self.assertEqual(link.state, State.FINISHED, link.error)
                        self.assertEqual(link.name, scraped_name + ".mp4")
                        self.assertEqual(
                            Path(link.path),
                            Path(tmp) / scraped_name / (scraped_name + ".mp4"))
                        self.assertEqual(Path(link.path).read_bytes(), b"media")
                    finally:
                        manager.shutdown()
            finally:
                grabber.stop()

    def test_completion_moves_the_reservation_and_uses_the_real_name(self):
        from unittest.mock import patch

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(download_dir=tmp)
            # The store is shared by ManagerTest; keep this package out of it.
            with patch.object(DownloadManager, "_store_path",
                              return_value=Path(tmp) / "downloads.json"):
                manager = DownloadManager(settings,
                                          AccountStore(Path(tmp) / "accounts.json"),
                                          StatsTracker())
                try:
                    package = manager.add_package("Media")
                    link = manager.add_link(package, url="https://example.com/watch/1",
                                            name="watch", engine="ytdlp")
                    reserved = link.path
                    destination = Path(reserved)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    output = destination.with_name(destination.name + ".mp4")
                    output.write_bytes(b"media")
                    manager._on_done(package, link, str(output),
                                     output.stat().st_size, {})
                    self.assertEqual(link.name, "watch.mp4")
                    self.assertNotIn(reserved, manager._taken_paths)
                    self.assertIn(str(output), manager._taken_paths)
                finally:
                    manager.shutdown()

    def test_concurrent_extensionless_ytdlp_links_keep_distinct_stems(self):
        from unittest.mock import patch

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "Media"
            media.mkdir(parents=True)
            stale = media / "watch.mp4"
            stale.write_bytes(b"stale-media")
            fake = Path(tmp) / "yt-dlp"
            fake.write_text('''#!/usr/bin/env python3
import sys
args = sys.argv[1:]
output = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
with open(output, "wb") as handle:
    handle.write(args[-1].encode())
''')
            fake.chmod(0o755)
            settings = Settings(download_dir=tmp, ytdlp_path=str(fake))
            settings.max_concurrent = 2
            with patch.object(DownloadManager, "_store_path",
                              return_value=Path(tmp) / "downloads.json"):
                manager = DownloadManager(settings,
                                          AccountStore(Path(tmp) / "accounts.json"),
                                          StatsTracker())
                try:
                    package = manager.add_package("Media")
                    first = manager.add_link(
                        package, url="https://example.com/watch/one",
                        name="watch", engine="ytdlp")
                    second = manager.add_link(
                        package, url="https://example.com/watch/two",
                        name="watch", engine="ytdlp")
                    self.assertNotEqual(first.path, second.path)
                    manager.start_all()
                    deadline = time.time() + 20
                    while time.time() < deadline:
                        manager.tick()
                        if all(link.state in (State.FINISHED, State.FAILED)
                               for link in (first, second)):
                            break
                        time.sleep(0.03)
                    self.assertEqual(first.state, State.FINISHED, first.error)
                    self.assertEqual(second.state, State.FINISHED, second.error)
                    self.assertNotEqual(first.path, second.path,
                                        "both links resolved to one output")
                    self.assertEqual(Path(first.path).read_bytes(),
                                     b"https://example.com/watch/one")
                    self.assertEqual(Path(second.path).read_bytes(),
                                     b"https://example.com/watch/two")
                    self.assertEqual(stale.read_bytes(), b"stale-media")
                finally:
                    manager.shutdown()

    def test_remove_deletes_extensionless_ytdlp_partial(self):
        from unittest.mock import patch

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(download_dir=tmp)
            with patch.object(DownloadManager, "_store_path",
                              return_value=Path(tmp) / "downloads.json"):
                manager = DownloadManager(settings,
                                          AccountStore(Path(tmp) / "accounts.json"),
                                          StatsTracker())
                try:
                    package = manager.add_package("Media")
                    link = manager.add_link(package, url="https://example.com/watch/1",
                                            name="watch", engine="ytdlp")
                    partial = Path(link.path + ".mp4.part")
                    partial.parent.mkdir(parents=True, exist_ok=True)
                    partial.write_bytes(b"partial")
                    manager.remove_links([link.uid], delete_files=True)
                    self.assertFalse(partial.exists(),
                                     "the yt-dlp sibling partial was left behind")
                finally:
                    manager.shutdown()

    def test_scheduler_honors_global_limit_and_per_host_limit(self):
        from unittest.mock import patch
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        class DummyJob:
            def request_stop(self, pause=False):
                pass

            def request_cancel(self):
                pass

        def started_count(max_concurrent: int, max_per_host: int,
                          hosts: list[str]) -> int:
            with tempfile.TemporaryDirectory() as tmp, \
                    patch.object(DownloadManager, "_store_path",
                                 return_value=Path(tmp) / "downloads.json"):
                settings = Settings(download_dir=tmp)
                settings.max_concurrent = max_concurrent
                settings.max_per_host = max_per_host
                manager = DownloadManager(
                    settings, AccountStore(Path(tmp) / "accounts.json"),
                    StatsTracker())
                try:
                    package = manager.add_package("Pkg")
                    for index, host in enumerate(hosts):
                        manager.add_link(
                            package,
                            url=f"https://{host}.example/file{index}.bin",
                            name=f"file{index}.bin")
                    started: list[str] = []

                    def fake_start(_package, link):
                        link.state = State.ACTIVE
                        manager._jobs[link.uid] = DummyJob()
                        started.append(link.uid)

                    with patch.object(manager, "_start_link", side_effect=fake_start):
                        manager._schedule()
                    return len(started)
                finally:
                    manager._jobs.clear()
                    manager.shutdown()

        hosts = ["one", "two", "three", "four", "five"]
        self.assertEqual(started_count(4, 1, hosts), 4,
                         "a low per-host limit must not cap the global limit")
        self.assertEqual(started_count(2, 5, hosts), 2,
                         "a high per-host limit must not exceed max_concurrent")
        self.assertEqual(started_count(4, 2, ["same"] * 5), 2,
                         "one host must still respect max_per_host")

    def test_ytdlp_job_gets_a_snapshot_of_reserved_paths(self):
        from unittest.mock import patch
        from jdlite.accounts import AccountStore
        from jdlite.engines import JobError
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        class FakeJob:
            def __init__(self, url, options, **_kwargs):
                self.url = url
                self.options = options

            def run(self):
                raise JobError("options snapshot only")

            def request_stop(self, pause=False):
                pass

            def request_cancel(self):
                pass

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(DownloadManager, "_store_path",
                             return_value=Path(tmp) / "downloads.json"):
            settings = Settings(download_dir=tmp)
            manager = DownloadManager(
                settings, AccountStore(Path(tmp) / "accounts.json"),
                StatsTracker())
            try:
                package = manager.add_package("Media")
                link = manager.add_link(
                    package, url="https://example.com/watch", name="movie.mp4",
                    engine="ytdlp")
                with patch("jdlite.manager.YtdlpJob", FakeJob):
                    manager._schedule()
                    job = manager._jobs[link.uid]
                    reserved = job.options.reserved_paths
                    self.assertIsInstance(reserved, frozenset)
                    self.assertIn(link.path, reserved)
                    later = str(Path(tmp) / "later.bin")
                    manager._taken_paths.add(later)
                    self.assertNotIn(later, reserved,
                                     "worker threads must not see later queue changes")
            finally:
                manager.shutdown()

    def test_existing_same_size_file_is_unverified_until_started(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            settings = Settings(download_dir=tmp)
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                package = manager.add_package("Existing")
                link = manager.add_link(package, url=server.url("/file.bin"),
                                        name="file.bin", size=len(PAYLOAD))
                dest = Path(tmp) / "file.bin"
                stale = b"Q" * len(PAYLOAD)
                dest.write_bytes(stale)
                link.path = str(dest)

                manager.start_all()
                manager.tick()
                self.assertEqual(link.state, State.UNVERIFIED,
                                 "a same-size file must not count as the download")
                self.assertEqual(State.label(link.state), "File exists (unverified)")
                self.assertEqual(dest.read_bytes(), stale)
                self.assertEqual(server.served(), 0, "marking must not download anything")

                manager.pause_links([link.uid])
                manager.stop_links([link.uid])
                self.assertEqual(link.state, State.UNVERIFIED,
                                 "a terminal unverified link must not become pausable")

                # Start on an unverified link downloads it and lets _finalise
                # prove the bytes: different content must not be kept.
                manager.start_all()
                self.assertEqual(link.state, State.QUEUED)
                self.assertEqual(link.downloaded, 0,
                                 "a queued verification must not show the old file as progress")
                deadline = time.time() + 20
                while time.time() < deadline:
                    manager.tick()
                    if link.state in (State.FINISHED, State.FAILED):
                        break
                    time.sleep(0.03)
                self.assertEqual(link.state, State.FINISHED, link.error)
                new_path = Path(link.path)
                self.assertNotEqual(new_path, dest)
                self.assertEqual(new_path.read_bytes(), PAYLOAD)
                self.assertEqual(dest.read_bytes(), stale, "the existing file must be kept")
                self.assertEqual(
                    sorted(p.name for p in Path(tmp).iterdir() if p.suffix == ".bin"),
                    ["file (1).bin", "file.bin"],
                )
            finally:
                manager.shutdown()

    def test_persisted_remote_skipped_link_becomes_unverified(self):
        from jdlite.accounts import AccountStore
        from jdlite.config import config_dir
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            dest = Path(tmp) / "old.bin"
            stale = b"S" * len(PAYLOAD)
            dest.write_bytes(stale)
            store = config_dir() / "downloads.json"
            store.parent.mkdir(parents=True, exist_ok=True)
            store.write_text(json.dumps({"packages": [{
                "uid": "pkg-old",
                "name": "Old",
                "links": [{
                    "uid": "link-old",
                    "url": server.url("/file.bin"),
                    "name": "old.bin",
                    "size": len(PAYLOAD),
                    "downloaded": len(PAYLOAD),
                    "state": "skipped",
                    "engine": "http",
                    "path": str(dest),
                }],
            }]}))
            manager = DownloadManager(Settings(download_dir=tmp),
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                link = manager.lookup("link-old")[1]
                self.assertEqual(link.state, State.UNVERIFIED,
                                 "old 'Already exists' entries must become unverified")
                manager.start_all()
                deadline = time.time() + 20
                while time.time() < deadline:
                    manager.tick()
                    if link.state in (State.FINISHED, State.FAILED):
                        break
                    time.sleep(0.03)
                self.assertEqual(link.state, State.FINISHED, link.error)
                self.assertNotEqual(Path(link.path), dest)
                self.assertEqual(Path(link.path).read_bytes(), PAYLOAD)
                self.assertEqual(dest.read_bytes(), stale)
            finally:
                manager.shutdown()
            store.unlink(missing_ok=True)

    def test_pause_at_completion_keeps_single_verified_output(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            manager = DownloadManager(Settings(download_dir=tmp),
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                package = manager.add_package("Boundary")
                link = manager.add_link(package, url=server.url("/file.bin"),
                                        name="file.bin", size=len(PAYLOAD))
                dest = Path(tmp) / "file.bin"
                stale = b"B" * len(PAYLOAD)
                dest.write_bytes(stale)
                link.path = str(dest)

                manager.start_all()
                manager.tick()  # marks the existing file unverified
                self.assertEqual(link.state, State.UNVERIFIED)
                manager.start_all()  # queue the verification download
                manager.tick()       # start it
                self.assertEqual(link.state, State.ACTIVE)

                # Wait for the bytes to be finalised without processing the
                # queued done event: the completion boundary.
                thread = manager._threads.get(link.uid)
                self.assertIsNotNone(thread)
                deadline = time.time() + 20
                while time.time() < deadline and thread.is_alive():
                    time.sleep(0.01)
                self.assertFalse(thread.is_alive())
                unique = Path(tmp) / "file (1).bin"
                self.assertTrue(unique.exists(), "the job should have finalised")
                self.assertEqual(sha(unique), PAYLOAD_HASH)

                manager.pause_links([link.uid])
                self.assertEqual(link.state, State.FINISHED,
                                 "a pause after finalisation must settle as Finished")
                self.assertEqual(Path(link.path), unique)
                self.assertEqual(
                    sorted(p.name for p in Path(tmp).iterdir() if p.suffix == ".bin"),
                    ["file (1).bin", "file.bin"],
                )
                self.assertEqual(dest.read_bytes(), stale)

                served = server.served()
                manager.start_all()  # Finished links must not be restarted
                for _ in range(5):
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(link.state, State.FINISHED)
                self.assertEqual(
                    sorted(p.name for p in Path(tmp).iterdir() if p.suffix == ".bin"),
                    ["file (1).bin", "file.bin"],
                    "Start must not create a second output",
                )
                self.assertEqual(server.served(), served,
                                 "Start must not download the finished file again")
                manager.stop_links([link.uid])
                self.assertEqual(link.state, State.FINISHED)
            finally:
                manager.shutdown()

    def test_pause_settles_a_result_ready_before_the_done_event(self):
        from types import SimpleNamespace

        from jdlite.accounts import AccountStore
        from jdlite.engines import Result
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp:
            manager = DownloadManager(Settings(download_dir=tmp),
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                package = manager.add_package("ReadyBeforeEvent")
                link = manager.add_link(package, url="http://example.invalid/ready.bin",
                                        name="ready.bin", size=len(PAYLOAD))
                dest = Path(tmp) / "ready.bin"
                dest.write_bytes(PAYLOAD)
                link.path = str(dest)
                link.state = State.ACTIVE
                # The engine has a verified result but _run_job has not put the
                # done event on the queue yet.
                manager._jobs[link.uid] = SimpleNamespace(
                    completed=Result(str(dest), len(PAYLOAD), {}),
                    request_stop=lambda pause=False: None,
                )
                manager.pause_links([link.uid])
                self.assertEqual(link.state, State.FINISHED,
                                 "a ready result must settle before the event")
                self.assertEqual(link.path, str(dest))
                self.assertNotIn(link.uid, manager._results)

                # The done event arriving late must not apply the result twice.
                manager._events.put(("done", link.uid, str(dest), len(PAYLOAD), {}))
                manager.tick()
                self.assertEqual(link.state, State.FINISHED)
                self.assertEqual(dest.read_bytes(), PAYLOAD)
            finally:
                manager.shutdown()

    def test_pause_inside_finalise_keeps_the_single_output(self):
        from unittest import mock

        from jdlite.accounts import AccountStore
        from jdlite.engine_http import HttpJob
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            manager = DownloadManager(Settings(download_dir=tmp),
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            gate = threading.Event()
            entered = threading.Event()
            original = HttpJob._finalise

            def gated(job, expected):
                # Hold the job after the bytes are finalised and published,
                # before run() can return and _run_job can enqueue done.
                result = original(job, expected)
                entered.set()
                gate.wait(20)
                return result

            try:
                with mock.patch.object(HttpJob, "_finalise", gated):
                    package = manager.add_package("FinaliseBoundary")
                    link = manager.add_link(package, url=server.url("/file.bin"),
                                            name="file.bin", size=len(PAYLOAD))
                    dest = Path(tmp) / "file.bin"
                    stale = b"C" * len(PAYLOAD)
                    dest.write_bytes(stale)
                    link.path = str(dest)
                    manager.start_all()
                    manager.tick()
                    self.assertEqual(link.state, State.UNVERIFIED)
                    manager.start_all()
                    manager.tick()
                    self.assertTrue(entered.wait(20), "job never reached finalisation")
                    unique = Path(tmp) / "file (1).bin"
                    self.assertTrue(unique.exists())
                    self.assertEqual(sha(unique), PAYLOAD_HASH)
                    served = server.served()

                    manager.pause_links([link.uid])
                    self.assertEqual(link.state, State.FINISHED,
                                     "pause inside finalisation must settle Finished")
                    self.assertEqual(Path(link.path), unique)
                    manager.start_all()
                    for _ in range(5):
                        manager.tick()
                        time.sleep(0.02)
                    self.assertEqual(link.state, State.FINISHED)
                    self.assertEqual(server.served(), served,
                                     "Start must not download the finished file again")

                    gate.set()
                    thread = manager._threads.get(link.uid)
                    deadline = time.time() + 20
                    while time.time() < deadline and thread and thread.is_alive():
                        manager.tick()
                        time.sleep(0.01)
                    self.assertEqual(link.state, State.FINISHED)
                    self.assertEqual(
                        sorted(p.name for p in Path(tmp).iterdir() if p.suffix == ".bin"),
                        ["file (1).bin", "file.bin"],
                    )
                    self.assertEqual(dest.read_bytes(), stale)
            finally:
                gate.set()
                manager.shutdown()

    def test_pause_or_stop_after_finished_does_not_requeue(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            manager = DownloadManager(Settings(download_dir=tmp),
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                package = manager.add_package("Finished")
                link = manager.add_link(package, url=server.url("/file.bin"),
                                        name="done.bin", size=len(PAYLOAD))
                dest = Path(tmp) / "done.bin"
                link.path = str(dest)
                manager.start_all()
                deadline = time.time() + 20
                while time.time() < deadline:
                    manager.tick()
                    if link.state == State.FINISHED:
                        break
                    time.sleep(0.02)
                self.assertEqual(link.state, State.FINISHED, link.error)
                served = server.served()

                manager.pause_links([link.uid])
                manager.stop_links([link.uid])
                manager.pause_all()
                manager.stop_all()
                self.assertEqual(link.state, State.FINISHED,
                                 "pause/stop must not overwrite a finished link")
                manager.start_all()
                for _ in range(5):
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(link.state, State.FINISHED)
                self.assertEqual(server.served(), served, "no re-download on Start")
                self.assertEqual(sha(dest), PAYLOAD_HASH)
                self.assertEqual(
                    sorted(p.name for p in Path(tmp).iterdir() if p.suffix == ".bin"),
                    ["done.bin"],
                )
            finally:
                manager.shutdown()

    def test_progress_events_do_not_overwrite_connection_count(self):
        from unittest import mock

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
            manager = DownloadManager(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                StatsTracker())
            try:
                package = manager.add_package("Connections")
                link = manager.add_link(
                    package, url="https://example.test/count.bin",
                    name="count.bin", size=4096, skip_duplicates=False)
                link.state = State.ACTIVE
                manager._events.put(("connections", link.uid,
                                     {"connections": 2}))
                manager.tick()
                self.assertEqual(link.connections, 2)

                # An older progress event can still carry a stale count.
                manager._events.put(("progress", link.uid, {
                    "downloaded": 1024, "size": 4096, "speed": 512.0,
                    "connections": 4,
                }))
                manager.tick()
                self.assertEqual(link.connections, 2,
                                 "progress must not overwrite the explicit count")
                self.assertEqual(link.downloaded, 1024)
                self.assertEqual(link.speed, 512.0)

                manager._events.put(("connections", link.uid,
                                     {"connections": 1}))
                manager._events.put(("progress", link.uid, {
                    "downloaded": 2048, "size": 4096, "speed": 256.0,
                    "connections": 3,
                }))
                manager.tick()
                self.assertEqual(link.connections, 1)
                self.assertEqual(link.downloaded, 2048)

                manager._events.put(("connections", link.uid,
                                     {"connections": 0}))
                manager.tick()
                self.assertEqual(link.connections, 0)
            finally:
                manager.shutdown()

    def test_stop_links_holds_without_retrying_or_setting_an_error(self):
        from unittest import mock

        import jdlite.manager as manager_module
        from jdlite.accounts import AccountStore
        from jdlite.engines import JobError, JobStopped
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        started: list[object] = []

        class FakeJob:
            def __init__(self, url, options, **kwargs):
                self.emit = kwargs.get("emit")
                self.stop = threading.Event()
                self.pause_intent = False
                self.cancelled = threading.Event()
                self.completed = None
                self.finalising = False

            def request_stop(self, pause=False):
                self.pause_intent = pause
                self.stop.set()

            def request_cancel(self):
                self.cancelled.set()
                self.stop.set()

            def run(self):
                started.append(self)
                self.emit("progress", downloaded=4096, size=100000)
                if self.stop.wait(5):
                    raise JobStopped(self.pause_intent)
                raise JobError("Ex-Load: You have to wait 23 hours")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(manager_module, "HttpJob", FakeJob), \
                mock.patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
            manager = DownloadManager(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                StatsTracker())
            try:
                package = manager.add_package("Stopped")
                link = manager.add_link(
                    package, url="https://ex-load.com/abcdefghijkl/x.rar.html",
                    name="x.rar", size=100000, host="Ex-Load")
                link.meta["hoster"] = "exload"
                manager.start_all()
                manager.tick()
                deadline = time.time() + 5
                while time.time() < deadline and link.downloaded == 0:
                    manager.tick()
                    time.sleep(0.01)
                self.assertEqual(link.state, State.ACTIVE)
                self.assertEqual(len(started), 1)

                manager.stop_links([link.uid])
                self.assertEqual(link.state, State.QUEUED)
                self.assertEqual(link.error, "")

                # Late events from the halted job must not revive the link,
                # add the wait-limit error, or start a second page request.
                manager._events.put(("progress", link.uid,
                                     {"downloaded": 5000, "size": 100000,
                                      "speed": 7.0}))
                manager._events.put(("failed", link.uid,
                                     "Ex-Load: You have to wait 23 hours, 58 "
                                     "minutes, 40 seconds till next download"))
                deadline = time.time() + 0.8
                while time.time() < deadline:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(len(started), 1,
                                 "Stop must not start the link again")
                self.assertEqual(link.state, State.QUEUED)
                self.assertEqual(link.error, "")
                self.assertEqual(link.downloaded, 5000)
                self.assertNotIn("next_try", link.meta)
                self.assertNotIn("attempts", link.meta)

                # The hold survives a restart: loading must not start it.
                manager.shutdown()
                manager = DownloadManager(
                    Settings(download_dir=tmp),
                    AccountStore(Path(tmp) / "accounts.json"),
                    StatsTracker())
                restored = manager.lookup(link.uid)[1]
                self.assertEqual(restored.state, State.QUEUED)
                self.assertEqual(restored.error, "")
                deadline = time.time() + 0.8
                while time.time() < deadline:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(len(started), 1,
                                 "Stop must survive a restart")

                # A deliberate Start releases the stopped link.
                manager.start_links([restored.uid])
                deadline = time.time() + 5
                while time.time() < deadline and len(started) < 2:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(len(started), 2)
                self.assertEqual(restored.state, State.ACTIVE)
            finally:
                manager.shutdown()

    def test_restart_ignores_late_events_from_the_stopped_job(self):
        from unittest import mock

        import jdlite.manager as manager_module
        from jdlite.accounts import AccountStore
        from jdlite.engines import JobChallenge, JobPassword, Result
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        late_errors = {
            "failure": JobError("old job failed after Stop and Start"),
            "challenge": JobChallenge(
                "old job needs a captcha", "Cloudflare", 403,
                "https://example.test/captcha"),
            "password": JobPassword(
                "old job needs a password",
                "https://example.test/password"),
        }
        for label, late_error in late_errors.items():
            with self.subTest(late_event=label), \
                    tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(DownloadManager, "_store_path",
                                      return_value=Path(tmp) / "downloads.json"):
                created = []
                old_started = threading.Event()
                release_old = threading.Event()
                new_started = threading.Event()

                class FakeJob:
                    def __init__(self, url, options, **kwargs):
                        self.emit = kwargs.get("emit")
                        self.dest = options.dest
                        self.stop = threading.Event()
                        self.cancelled = threading.Event()
                        self.completed = None
                        self.finalising = False
                        self.first = not created
                        created.append(self)

                    def request_stop(self, pause=False):
                        self.stop.set()

                    def request_cancel(self):
                        self.cancelled.set()
                        self.stop.set()

                    def run(self):
                        if self.first:
                            self.emit("progress", downloaded=2048, size=4096)
                            old_started.set()
                            release_old.wait(5)
                            raise late_error
                        new_started.set()
                        payload = b"restarted payload"
                        Path(self.dest).write_bytes(payload)
                        self.emit("progress", downloaded=len(payload),
                                  size=len(payload))
                        return Result(str(self.dest), len(payload), {})

                manager = DownloadManager(
                    Settings(download_dir=tmp),
                    AccountStore(Path(tmp) / "accounts.json"),
                    StatsTracker())
                try:
                    with mock.patch.object(manager_module, "HttpJob", FakeJob):
                        package = manager.add_package("Restart")
                        link = manager.add_link(
                            package, url="https://example.test/restart.bin",
                            name="restart.bin", size=4096,
                            skip_duplicates=False)
                        manager.start_all()
                        manager.tick()
                        deadline = time.time() + 5
                        while time.time() < deadline and not old_started.is_set():
                            manager.tick()
                            time.sleep(0.01)
                        self.assertTrue(old_started.is_set(),
                                        "the first job did not start")
                        old_thread = manager._threads.get(link.uid)
                        self.assertIsNotNone(old_thread)

                        manager.stop_links([link.uid])
                        self.assertEqual(link.state, State.QUEUED)
                        self.assertEqual(link.error, "")

                        # Start while the stopped job is still blocked. Its
                        # late failure, challenge or password must not touch
                        # the restarted link or delay the new job.
                        manager.start_links([link.uid])
                        release_old.set()
                        old_thread.join(timeout=5)
                        self.assertFalse(old_thread.is_alive())

                        deadline = time.time() + 3
                        while time.time() < deadline and link.state != State.FINISHED:
                            manager.tick()
                            time.sleep(0.01)

                        self.assertEqual(link.state, State.FINISHED, link.error)
                        self.assertEqual(link.error, "")
                        self.assertEqual(len(created), 2,
                                         "the restarted link did not start a new job")
                        self.assertTrue(new_started.is_set())
                        self.assertEqual(manager.captcha_queue(), [])
                        self.assertNotIn("challenge", link.meta)
                        self.assertNotIn("attempts", link.meta)
                        self.assertNotIn("next_try", link.meta)
                        self.assertEqual(Path(link.path).read_bytes(),
                                         b"restarted payload")
                finally:
                    release_old.set()
                    manager.shutdown()

    def test_start_during_finalising_stop_ignores_late_failure(self):
        from unittest import mock

        import jdlite.manager as manager_module
        from jdlite.accounts import AccountStore
        from jdlite.engines import Result
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        created = []
        old_started = threading.Event()
        release_old = threading.Event()

        class FakeJob:
            def __init__(self, url, options, **kwargs):
                self.emit = kwargs.get("emit")
                self.dest = options.dest
                self.stop = threading.Event()
                self.cancelled = threading.Event()
                self.completed = None
                self.first = not created
                self.finalising = self.first
                created.append(self)

            def request_stop(self, pause=False):
                self.stop.set()

            def request_cancel(self):
                self.cancelled.set()
                self.stop.set()

            def run(self):
                if self.first:
                    old_started.set()
                    release_old.wait(5)
                    raise JobError("HTTP 404 old finalising failure")
                payload = b"finalising restart"
                Path(self.dest).write_bytes(payload)
                return Result(str(self.dest), len(payload), {})

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
            manager = DownloadManager(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                StatsTracker())
            try:
                with mock.patch.object(manager_module, "HttpJob", FakeJob):
                    package = manager.add_package("FinalisingRestart")
                    link = manager.add_link(
                        package, url="https://example.test/finalising.bin",
                        name="finalising.bin", size=4096,
                        skip_duplicates=False)
                    manager.start_all()
                    manager.tick()
                    deadline = time.time() + 5
                    while time.time() < deadline and not old_started.is_set():
                        manager.tick()
                        time.sleep(0.01)
                    self.assertTrue(old_started.is_set(),
                                    "the finalising job did not start")
                    old_thread = manager._threads.get(link.uid)
                    self.assertIsNotNone(old_thread)

                    manager.stop_links([link.uid])
                    self.assertEqual(link.state, State.ACTIVE,
                                     "a finalising link stays Active on Stop")
                    manager.start_links([link.uid])
                    release_old.set()
                    old_thread.join(timeout=5)
                    self.assertFalse(old_thread.is_alive())

                    deadline = time.time() + 3
                    while time.time() < deadline and link.state != State.FINISHED:
                        manager.tick()
                        time.sleep(0.01)

                    self.assertEqual(link.state, State.FINISHED, link.error)
                    self.assertEqual(link.error, "")
                    self.assertEqual(len(created), 2,
                                     "Start during finalising Stop was lost")
                    self.assertNotIn("attempts", link.meta)
                    self.assertNotIn("next_try", link.meta)
                    self.assertEqual(Path(link.path).read_bytes(),
                                     b"finalising restart")
            finally:
                release_old.set()
                manager.shutdown()

    def test_stop_links_holds_a_finalising_job_that_stops(self):
        from unittest import mock

        import jdlite.manager as manager_module
        from jdlite.accounts import AccountStore
        from jdlite.engines import JobError, JobStopped
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        started: list[object] = []

        class FakeJob:
            def __init__(self, url, options, **kwargs):
                self.emit = kwargs.get("emit")
                self.stop = threading.Event()
                self.pause_intent = False
                self.cancelled = threading.Event()
                self.completed = None
                self.finalising = True

            def request_stop(self, pause=False):
                self.pause_intent = pause
                self.stop.set()

            def request_cancel(self):
                self.cancelled.set()
                self.stop.set()

            def run(self):
                started.append(self)
                self.emit("progress", downloaded=4096, size=100000)
                if self.stop.wait(5):
                    self.finalising = False
                    raise JobStopped(self.pause_intent)
                raise JobError("timeout")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(manager_module, "HttpJob", FakeJob), \
                mock.patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
            manager = DownloadManager(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                StatsTracker())
            try:
                package = manager.add_package("Finalising")
                link = manager.add_link(
                    package, url="https://example.test/finalising.bin",
                    name="finalising.bin", size=100000)
                manager.start_all()
                manager.tick()
                deadline = time.time() + 5
                while time.time() < deadline and not started:
                    manager.tick()
                    time.sleep(0.01)
                self.assertEqual(link.state, State.ACTIVE)

                manager.stop_links([link.uid])
                # A finalising job stays Active until its outcome is known.
                self.assertNotIn(link.state, (State.PAUSED, State.QUEUED))
                deadline = time.time() + 0.8
                while time.time() < deadline:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(len(started), 1,
                                 "stop during finalisation must not retry")
                self.assertEqual(link.state, State.QUEUED)
                self.assertEqual(link.error, "")
            finally:
                manager.shutdown()

    def test_stop_links_leaves_non_running_states_alone(self):
        from unittest import mock

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
            manager = DownloadManager(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                StatsTracker())
            try:
                package = manager.add_package("States")
                paused = manager.add_link(
                    package, url="https://example.test/paused.bin",
                    name="paused.bin", skip_duplicates=False)
                failed = manager.add_link(
                    package, url="https://example.test/failed.bin",
                    name="failed.bin", skip_duplicates=False)
                waiting = manager.add_link(
                    package, url="https://example.test/waiting.bin",
                    name="waiting.bin", skip_duplicates=False)
                paused.state = State.PAUSED
                failed.state = State.FAILED
                failed.error = "HTTP 404 - file is not available"
                waiting.error = "wait limit reached"
                waiting.meta["next_try"] = time.time() + 60
                waiting.meta["attempts"] = 1

                manager.stop_links([paused.uid, failed.uid, waiting.uid])
                self.assertEqual(paused.state, State.PAUSED)
                self.assertEqual(failed.state, State.FAILED)
                self.assertEqual(failed.error, "HTTP 404 - file is not available")
                self.assertEqual(waiting.state, State.QUEUED)
                self.assertEqual(waiting.error, "")
                self.assertEqual(waiting.meta.get("manual_stop"), True)
                self.assertNotIn("next_try", waiting.meta)
                self.assertNotIn("attempts", waiting.meta)

                # The halted queued link stays halted while the queue runs.
                manager._schedule()
                self.assertEqual(waiting.state, State.QUEUED)
            finally:
                manager.shutdown()

    def test_stop_all_holds_finalising_and_waiting_links(self):
        from unittest import mock

        import jdlite.manager as manager_module
        from jdlite.accounts import AccountStore
        from jdlite.engines import JobError, JobStopped
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        started: list[str] = []

        class FakeJob:
            def __init__(self, url, options, **kwargs):
                self.url = url
                self.emit = kwargs.get("emit")
                self.stop = threading.Event()
                self.pause_intent = False
                self.cancelled = threading.Event()
                self.completed = None
                self.finalising = True

            def request_stop(self, pause=False):
                self.pause_intent = pause
                self.stop.set()

            def request_cancel(self):
                self.cancelled.set()
                self.stop.set()

            def run(self):
                started.append(self.url)
                self.emit("progress", downloaded=4096, size=100000)
                if self.stop.wait(5):
                    self.finalising = False
                    raise JobStopped(self.pause_intent)
                raise JobError("timeout")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(manager_module, "HttpJob", FakeJob), \
                mock.patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
            settings = Settings(download_dir=tmp)
            settings.max_concurrent = 1
            settings.max_per_host = 1
            manager = DownloadManager(
                settings, AccountStore(Path(tmp) / "accounts.json"),
                StatsTracker())
            try:
                package = manager.add_package("StopAllFinalising")
                finalising = manager.add_link(
                    package, url="https://example.test/finalising.bin",
                    name="finalising.bin", size=100000, skip_duplicates=False)
                waiting = manager.add_link(
                    package, url="https://example.test/waiting-final.bin",
                    name="waiting-final.bin", size=100000,
                    skip_duplicates=False)
                finalising_url, waiting_url = finalising.url, waiting.url
                manager.start_all()
                manager.tick()
                deadline = time.time() + 5
                while time.time() < deadline and (
                        started.count(finalising_url) < 1
                        or finalising.downloaded == 0):
                    manager.tick()
                    time.sleep(0.01)
                self.assertEqual(started, [finalising_url])
                self.assertEqual(finalising.state, State.ACTIVE)
                self.assertEqual(waiting.state, State.QUEUED)

                manager.stop_all()
                # Finalising stays Active until its outcome; waiting is held.
                self.assertNotIn(finalising.state, (State.PAUSED, State.QUEUED))
                self.assertEqual(waiting.state, State.QUEUED)
                self.assertEqual(waiting.error, "")
                deadline = time.time() + 0.5
                while time.time() < deadline:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(started, [finalising_url],
                                 "Stop All must not retry the finalising link")
                self.assertEqual(finalising.state, State.QUEUED)
                self.assertEqual(waiting.state, State.QUEUED)
                self.assertEqual(finalising.error, "")
                self.assertEqual(waiting.error, "")

                manager.start_links([finalising.uid])
                deadline = time.time() + 5
                while time.time() < deadline and not (
                        started.count(finalising_url) >= 2
                        and finalising.state == State.ACTIVE):
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(started.count(finalising_url), 2)
                self.assertEqual(started.count(waiting_url), 0,
                                 "the waiting link must not start with the first")
                deadline = time.time() + 0.4
                while time.time() < deadline:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(started.count(waiting_url), 0)
                self.assertEqual(waiting.state, State.QUEUED)
                self.assertEqual(waiting.error, "")
            finally:
                manager.shutdown()

    def test_stop_all_holds_running_and_waiting_links(self):
        from unittest import mock

        import jdlite.manager as manager_module
        from jdlite.accounts import AccountStore
        from jdlite.engines import JobError, JobStopped
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        started: list[str] = []

        class FakeJob:
            def __init__(self, url, options, **kwargs):
                self.url = url
                self.emit = kwargs.get("emit")
                self.stop = threading.Event()
                self.pause_intent = False
                self.cancelled = threading.Event()
                self.completed = None
                self.finalising = False

            def request_stop(self, pause=False):
                self.pause_intent = pause
                self.stop.set()

            def request_cancel(self):
                self.cancelled.set()
                self.stop.set()

            def run(self):
                started.append(self.url)
                self.emit("progress", downloaded=4096, size=100000)
                if self.stop.wait(5):
                    raise JobStopped(self.pause_intent)
                raise JobError("timeout")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(manager_module, "HttpJob", FakeJob), \
                mock.patch.object(DownloadManager, "_store_path",
                                  return_value=Path(tmp) / "downloads.json"):
            settings = Settings(download_dir=tmp)
            settings.max_concurrent = 1
            settings.max_per_host = 1
            accounts = AccountStore(Path(tmp) / "accounts.json")
            manager = DownloadManager(settings, accounts, StatsTracker())
            try:
                package = manager.add_package("StopAll")
                running = manager.add_link(
                    package, url="https://example.test/running.bin",
                    name="running.bin", size=100000, skip_duplicates=False)
                waiting = manager.add_link(
                    package, url="https://example.test/waiting.bin",
                    name="waiting.bin", size=100000, skip_duplicates=False)
                running_url, waiting_url = running.url, waiting.url
                manager.start_all()
                manager.tick()
                deadline = time.time() + 5
                while time.time() < deadline and (
                        started.count(running_url) < 1
                        or running.downloaded == 0):
                    manager.tick()
                    time.sleep(0.01)
                self.assertEqual(started, [running_url])
                self.assertEqual(running.state, State.ACTIVE)
                self.assertEqual(waiting.state, State.QUEUED)

                manager.stop_all()
                self.assertEqual(running.state, State.QUEUED)
                self.assertEqual(waiting.state, State.QUEUED)
                self.assertEqual(running.error, "")
                self.assertEqual(waiting.error, "")

                # Late events from the old job must not change either link.
                manager._events.put(("failed", running.uid,
                                     "Ex-Load: You have to wait 23 hours"))
                manager._events.put(("progress", running.uid,
                                     {"downloaded": 5000, "size": 100000,
                                      "speed": 7.0}))
                deadline = time.time() + 0.5
                while time.time() < deadline:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(started, [running_url],
                                 "Stop All must not start the waiting link")
                self.assertEqual(running.state, State.QUEUED)
                self.assertEqual(waiting.state, State.QUEUED)
                self.assertEqual(running.error, "")
                self.assertEqual(waiting.error, "")

                # Both holds survive a restart; Start releases only the link
                # named in the call.
                manager.shutdown()
                manager = DownloadManager(settings, accounts, StatsTracker())
                restored_running = manager.lookup(running.uid)[1]
                restored_waiting = manager.lookup(waiting.uid)[1]
                self.assertEqual(restored_running.state, State.QUEUED)
                self.assertEqual(restored_waiting.state, State.QUEUED)
                self.assertEqual(restored_running.error, "")
                self.assertEqual(restored_waiting.error, "")
                deadline = time.time() + 0.5
                while time.time() < deadline:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(started, [running_url],
                                 "Stop All holds must survive a restart")

                manager.start_links([restored_running.uid])
                deadline = time.time() + 5
                while time.time() < deadline and not (
                        started.count(running_url) >= 2
                        and restored_running.state == State.ACTIVE):
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(started.count(running_url), 2)
                self.assertEqual(started.count(waiting_url), 0,
                                 "the waiting link must not start with the first")
                self.assertEqual(restored_running.state, State.ACTIVE)
                deadline = time.time() + 0.5
                while time.time() < deadline:
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(started.count(waiting_url), 0)
                self.assertEqual(restored_waiting.state, State.QUEUED)
                self.assertEqual(restored_waiting.error, "")
            finally:
                manager.shutdown()

    def test_stop_all_at_completion_boundary_keeps_single_output(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            manager = DownloadManager(Settings(download_dir=tmp),
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                package = manager.add_package("StopBoundary")
                link = manager.add_link(package, url=server.url("/file.bin"),
                                        name="stop.bin", size=len(PAYLOAD))
                dest = Path(tmp) / "stop.bin"
                link.path = str(dest)
                manager.start_all()
                manager.tick()
                thread = manager._threads.get(link.uid)
                self.assertIsNotNone(thread)
                deadline = time.time() + 20
                while time.time() < deadline and thread.is_alive():
                    time.sleep(0.01)
                self.assertFalse(thread.is_alive())
                self.assertEqual(sha(dest), PAYLOAD_HASH)

                manager.stop_all()
                self.assertEqual(link.state, State.FINISHED,
                                 "stop_all must apply the queued completion")
                served = server.served()
                manager.start_all()
                for _ in range(5):
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(link.state, State.FINISHED)
                self.assertEqual(server.served(), served)
                self.assertEqual(
                    sorted(p.name for p in Path(tmp).iterdir() if p.suffix == ".bin"),
                    ["stop.bin"],
                )
            finally:
                manager.shutdown()

    def test_pause_at_completion_of_auto_extracting_archive(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("hello.txt", b"extracted")
        payload = buffer.getvalue()

        with tempfile.TemporaryDirectory() as tmp, LocalServer(payload) as server:
            settings = Settings(download_dir=tmp)
            settings.auto_extract = True
            settings.extract_delete_archive = False
            manager = DownloadManager(settings,
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                package = manager.add_package("ArchiveBoundary")
                link = manager.add_link(package, url=server.url("/archive.zip"),
                                        name="archive.zip", size=len(payload))
                dest = Path(tmp) / "archive.zip"
                link.path = str(dest)
                manager.start_all()
                manager.tick()
                thread = manager._threads.get(link.uid)
                self.assertIsNotNone(thread)
                deadline = time.time() + 20
                while time.time() < deadline and thread.is_alive():
                    time.sleep(0.01)
                self.assertFalse(thread.is_alive())
                self.assertEqual(dest.read_bytes(), payload)

                manager.pause_links([link.uid])
                self.assertNotIn(link.state, (State.PAUSED, State.QUEUED,
                                              State.UNVERIFIED))
                manager.stop_links([link.uid])
                self.assertNotIn(link.state, (State.PAUSED, State.QUEUED,
                                              State.UNVERIFIED))
                deadline = time.time() + 20
                while time.time() < deadline:
                    manager.tick()
                    if link.state == State.FINISHED:
                        break
                    time.sleep(0.02)
                self.assertEqual(link.state, State.FINISHED, link.error)
                self.assertEqual(dest.read_bytes(), payload)
                extracted = Path(tmp) / "archive"
                self.assertTrue((extracted / "hello.txt").exists(),
                               "extraction must complete after the boundary pause")
                served = server.served()
                manager.start_all()
                for _ in range(5):
                    manager.tick()
                    time.sleep(0.02)
                self.assertEqual(link.state, State.FINISHED)
                self.assertEqual(server.served(), served, "no second archive download")
                self.assertEqual(
                    sorted(p.name for p in Path(tmp).iterdir()
                           if p.name.endswith(".zip")),
                    ["archive.zip"],
                )
            finally:
                manager.shutdown()

    def test_verification_progress_never_uses_the_old_file(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                BIG_PAYLOAD, chunk_delay=0.1) as server:
            settings = Settings(download_dir=tmp)
            settings.chunks_per_file = 2
            manager = DownloadManager(settings,
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                package = manager.add_package("Progress")
                link = manager.add_link(package, url=server.url("/file.bin"),
                                        name="big.bin", size=len(BIG_PAYLOAD))
                dest = Path(tmp) / "big.bin"
                dest.write_bytes(b"W" * len(BIG_PAYLOAD))
                link.path = str(dest)

                manager.start_all()
                manager.tick()
                self.assertEqual(link.state, State.UNVERIFIED)
                manager.start_all()  # queue verification
                self.assertEqual(link.state, State.QUEUED)
                self.assertEqual(link.downloaded, 0)
                self.assertEqual(link.progress, 0.0,
                                 "queued verification must not show the old file as done")
                manager.tick()  # start it

                deadline = time.time() + 20
                while time.time() < deadline:
                    manager.tick()
                    if link.state in (State.FINISHED, State.FAILED):
                        break
                    if 0 < link.downloaded < link.size:
                        break
                    time.sleep(0.01)
                self.assertEqual(link.state, State.ACTIVE)
                self.assertIsNotNone(link.progress)
                self.assertLess(link.progress, 1.0,
                                "a running verification must not look complete")

                manager.pause_links([link.uid])
                self.assertEqual(link.state, State.PAUSED)
                self.assertLess(link.downloaded, link.size)
                self.assertLess(link.progress, 1.0,
                                "a paused verification must not look complete")
            finally:
                manager.shutdown()

    def test_resume_after_restart(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD, chunk_delay=0.02) as server:
            settings = Settings(download_dir=tmp)
            settings.chunks_per_file = 2
            accounts = AccountStore(Path(tmp) / "accounts.json")
            manager = DownloadManager(settings, accounts, StatsTracker())
            package = manager.add_package("Resume")
            link = manager.add_link(package, url=server.url("/slow.bin"), name="slow.bin")
            manager.start_all()
            deadline = time.time() + 20
            while time.time() < deadline:
                manager.tick()
                if manager.lookup(link.uid)[1].downloaded > 64 * 1024:
                    break
                time.sleep(0.02)
            manager.shutdown()
            part = Path(str(manager.lookup(link.uid)[1].path) + ".part")
            self.assertTrue(part.exists(), "partial file should survive a shutdown")
            partial_size = part.stat().st_size

            manager2 = DownloadManager(settings, accounts, StatsTracker())
            manager2.start_all()
            deadline = time.time() + 30
            while time.time() < deadline:
                manager2.tick()
                if manager2.lookup(link.uid)[1].state == State.FINISHED:
                    break
                time.sleep(0.02)
            finished = manager2.lookup(link.uid)[1]
            self.assertEqual(finished.state, State.FINISHED, finished.error)
            self.assertEqual(sha(Path(finished.path)), PAYLOAD_HASH)
            self.assertGreater(partial_size, 0)
            manager2.shutdown()

    def test_queue_is_persisted_right_after_adding(self):
        from jdlite.accounts import AccountStore
        from jdlite.config import config_dir
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            settings = Settings(download_dir=tmp)
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            url = server.url("/file.bin") + "?persist=1"
            package = manager.add_package("Persisted")
            self.assertIsNotNone(manager.add_link(package, url=url, name="persist.bin"))
            store = config_dir() / "downloads.json"
            deadline = time.time() + 4
            found = False
            while time.time() < deadline and not found:
                manager.tick()
                try:
                    data = json.loads(store.read_text())
                except (OSError, ValueError):
                    data = {}
                found = any(item.get("url") == url
                            for pkg in data.get("packages", [])
                            for item in pkg.get("links", []))
                if not found:
                    time.sleep(0.1)
            self.assertTrue(found, "a crash right after adding must not lose the link")
            manager.shutdown()

    def test_user_agent_setting_is_sent(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            settings = Settings(download_dir=tmp)
            settings.user_agent = "JDLiteTest/9.9"
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            package = manager.add_package("UA")
            link = manager.add_link(package, url=server.url("/file.bin"), name="ua.bin")
            manager.start_all()
            deadline = time.time() + 20
            while time.time() < deadline:
                manager.tick()
                if manager.lookup(link.uid)[1].state == State.FINISHED:
                    break
                time.sleep(0.05)
            self.assertEqual(server.last_user_agent(), "JDLiteTest/9.9")
            manager.shutdown()

    def test_missing_finished_file_is_flagged_not_requeued(self):
        from jdlite.accounts import AccountStore
        from jdlite.config import config_dir
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker
        from jdlite.store import write_json

        with tempfile.TemporaryDirectory() as tmp:
            package = Package(name="Gone")
            link = Link(url="https://example.invalid/gone.bin", name="gone.bin",
                        state=State.FINISHED, path=str(Path(tmp) / "gone.bin"),
                        size=10, downloaded=10)
            package.links.append(link)
            write_json(config_dir() / "downloads.json",
                       {"version": 1, "packages": [package.to_dict()]})
            manager = DownloadManager(Settings(download_dir=tmp),
                                      AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            restored = manager.lookup(link.uid)[1]
            self.assertEqual(restored.state, State.OFFLINE)
            self.assertIn("missing", restored.error)
            manager.shutdown()

    def test_extraction_is_resumed_after_a_restart(self):
        from jdlite.accounts import AccountStore
        from jdlite.config import config_dir
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker
        from jdlite.store import write_json

        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "payload.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.write(__file__, "test_note.py")
            package = Package(name="Extract")
            link = Link(url="https://example.invalid/payload.zip", name="payload.zip",
                        state=State.EXTRACTING, path=str(archive),
                        size=archive.stat().st_size)
            package.links.append(link)
            write_json(config_dir() / "downloads.json",
                       {"version": 1, "packages": [package.to_dict()]})
            settings = Settings(download_dir=tmp, auto_extract=True,
                                extract_delete_archive=True)
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            target = Path(tmp) / "payload"
            deadline = time.time() + 20
            while time.time() < deadline:
                manager.tick()
                current = manager.lookup(link.uid)[1]
                if target.is_dir() and current.meta.get("extracted"):
                    break
                time.sleep(0.05)
            current = manager.lookup(link.uid)[1]
            self.assertTrue(target.is_dir(), "extraction must resume after a restart")
            self.assertEqual(current.state, State.FINISHED)
            self.assertEqual(current.path, str(target))
            self.assertFalse(archive.exists())
            manager.shutdown()

    def test_failed_extraction_is_reported_on_the_link(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp:
            # Every backend refuses this one, so the failure path stays covered
            # whether or not unrar/7zip are installed.
            archive = Path(tmp) / "broken.rar"
            archive.write_bytes(b"this is not a RAR archive")
            settings = Settings(download_dir=tmp)
            settings.auto_extract = True
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            try:
                package = manager.add_package("Broken")
                link = manager.add_link(package, url="https://example.invalid/broken.rar",
                                        name="broken.rar", size=archive.stat().st_size)
                link.path = str(archive)
                link.state = State.FINISHED
                manager._pending_extraction.append(link.uid)
                deadline = time.time() + 20
                while time.time() < deadline:
                    manager.tick()
                    if link.error or link.meta.get("extracted"):
                        break
                    time.sleep(0.02)
                self.assertEqual(link.state, State.FINISHED)
                self.assertIn("extraction failed", link.error.lower())
                self.assertTrue(link.extraction_error)
                self.assertNotIn("extraction failed", link.extraction_error)
                self.assertIn("extraction failed", link.comment)
                self.assertFalse((Path(tmp) / "broken").exists(),
                                 "a failed extraction must not leave a partial directory")
            finally:
                manager.shutdown()

    @unittest.skipUnless(libarchive.available(), "system libarchive is not available")
    def test_multipart_set_waits_for_every_volume_and_retries(self):
        from unittest import mock

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
                "jdlite.manager.config_dir", return_value=Path(tmp) / "config"):
            settings = Settings(download_dir=tmp)
            settings.auto_extract = True
            settings.extract_delete_archive = True
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            manager._running = False  # only the completion path is exercised
            try:
                package = manager.add_package("Set")
                # The first volume is a real archive (libarchive reads it by
                # content); the other two had to be renamed by a destination
                # collision and must still belong to the same set.
                names = ["show.part1.rar", "show.part2 (1).rar", "show.part3 (1).rar"]
                with zipfile.ZipFile(Path(tmp) / names[0], "w") as handle:
                    handle.writestr("hello.txt", b"set")
                links = []
                for index, name in enumerate(names):
                    requested = f"show.part{index + 1}.rar"
                    if index:
                        (Path(tmp) / name).write_bytes(b"volume")
                    link = manager.add_link(
                        package, url=f"https://example.invalid/{requested}",
                        name=requested, size=(Path(tmp) / name).stat().st_size)
                    link.path = str(Path(tmp) / name)
                    links.append(link)
                first = links[0]
                for index, link in enumerate(links):
                    link.state = State.FINISHED
                    manager._on_done(package, link, str(link.path),
                                     Path(link.path).stat().st_size, {})
                    if index < len(links) - 1:
                        self.assertEqual(first.state, State.FINISHED)
                        self.assertIn("waiting for the other volumes", first.comment)
                        self.assertFalse((Path(tmp) / "show").exists(),
                                         "the set extracted before every volume arrived")
                for thread in list(manager._archive_pool):
                    thread.join(timeout=30)
                manager.tick()
                self.assertEqual((Path(tmp) / "show" / "hello.txt").read_bytes(), b"set")
                self.assertFalse((Path(tmp) / "show.part1").exists())
                self.assertFalse((Path(tmp) / "show.part2 (1)").exists())
                self.assertNotIn("waiting for the other volumes", first.comment)
                self.assertEqual(first.error, "",
                                 "the whole set must extract successfully")
                self.assertTrue(first.meta.get("extracted"))
                self.assertEqual(first.path, str(Path(tmp) / "show"))
                self.assertFalse((Path(tmp) / "show.part1.rar").exists(),
                                 "the archive is deleted after a successful extraction")
                self.assertFalse((Path(tmp) / "show.part2 (1).rar").exists(),
                                 "every volume of the set is deleted with the archive")
                self.assertFalse((Path(tmp) / "show.part3 (1).rar").exists())
                for sibling in links[1:]:
                    self.assertTrue(sibling.meta.get("extracted"))
                    self.assertEqual(sibling.path, str(Path(tmp) / "show"),
                                     "a deleted volume points at the extracted payload")
            finally:
                manager.shutdown()

    def test_failed_extraction_is_announced_and_blocks_the_success_notice(self):
        from unittest import mock

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
                "jdlite.manager.config_dir", return_value=Path(tmp) / "config"):
            archive = Path(tmp) / "broken.rar"
            archive.write_bytes(b"this is not a RAR archive")
            settings = Settings(download_dir=tmp)
            settings.auto_extract = True
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            manager._running = False
            notes: list[tuple[str, str]] = []
            manager.notification.connect(
                lambda title, message: notes.append((title, message)))
            try:
                package = manager.add_package("Broken")
                link = manager.add_link(package, url="https://example.invalid/broken.rar",
                                        name="broken.rar", size=archive.stat().st_size)
                link.path = str(archive)
                link.state = State.FINISHED
                manager._on_done(package, link, str(archive), archive.stat().st_size, {})
                for thread in list(manager._archive_pool):
                    thread.join(timeout=30)
                manager.tick()
                self.assertTrue(link.extraction_failed)
                self.assertTrue(link.extraction_error)
                self.assertNotIn("extraction failed", link.extraction_error)
                self.assertEqual([title for title, _message in notes],
                                 ["Extraction failed"])
                self.assertIn("broken.rar", notes[0][1])

                # A later download finishing must not claim a clean success.
                plain = Path(tmp) / "next.bin"
                plain.write_bytes(b"payload")
                other = manager.add_link(package, url="https://example.invalid/next.bin",
                                         name="next.bin", size=plain.stat().st_size)
                other.path = str(plain)
                other.state = State.FINISHED
                manager._on_done(package, other, str(plain), plain.stat().st_size, {})
                self.assertEqual([title for title, _message in notes],
                                 ["Extraction failed"],
                                 "an already reported failure was announced again")
            finally:
                manager.shutdown()

    def test_completion_notice_counts_failed_downloads(self):
        from unittest import mock

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
                "jdlite.manager.config_dir", return_value=Path(tmp) / "config"):
            settings = Settings(download_dir=tmp)
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            manager._running = False
            notes: list[tuple[str, str]] = []
            manager.notification.connect(
                lambda title, message: notes.append((title, message)))
            try:
                package = manager.add_package("Mixed")
                failed = manager.add_link(package,
                                          url="https://example.invalid/missing.bin",
                                          name="missing.bin")
                failed.state = State.FAILED
                failed.error = "404 Not Found"
                payload = Path(tmp) / "ok.bin"
                payload.write_bytes(b"ok")
                done = manager.add_link(package, url="https://example.invalid/ok.bin",
                                        name="ok.bin", size=2)
                done.path = str(payload)
                manager._on_done(package, done, str(payload), 2, {})
                self.assertEqual(notes,
                                 [("Downloads finished with errors",
                                   "missing.bin: 404 Not Found")],
                                 "a failed link must not be reported as a clean finish")
            finally:
                manager.shutdown()

    @unittest.skipUnless(libarchive.available(), "system libarchive is not available")
    def test_removing_the_remaining_volumes_releases_the_set(self):
        from unittest import mock

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
                "jdlite.manager.config_dir", return_value=Path(tmp) / "config"):
            settings = Settings(download_dir=tmp)
            settings.auto_extract = True
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            manager._running = False
            try:
                package = manager.add_package("Set")
                with zipfile.ZipFile(Path(tmp) / "show.part1.rar", "w") as handle:
                    handle.writestr("hello.txt", b"set")
                (Path(tmp) / "show.part2.rar").write_bytes(b"volume")
                links = []
                for name in ("show.part1.rar", "show.part2.rar"):
                    link = manager.add_link(
                        package, url=f"https://example.invalid/{name}", name=name,
                        size=(Path(tmp) / name).stat().st_size)
                    link.path = str(Path(tmp) / name)
                    links.append(link)
                first, second = links
                first.state = State.FINISHED
                manager._on_done(package, first, str(first.path),
                                 Path(first.path).stat().st_size, {})
                self.assertIn("waiting for the other volumes", first.comment)
                self.assertFalse((Path(tmp) / "show").exists())

                # The missing volume is deleted from the queue, so it will
                # never arrive: the row must stop claiming that it will.
                manager.remove_links([second.uid])
                for thread in list(manager._archive_pool):
                    thread.join(timeout=30)
                manager.tick()
                self.assertNotIn("waiting for the other volumes", first.comment)
                self.assertTrue((Path(tmp) / "show" / "hello.txt").is_file())
            finally:
                manager.shutdown()

    @unittest.skipUnless(libarchive.available(), "system libarchive is not available")
    def test_deleting_without_a_subfolder_keeps_the_row_finished(self):
        from unittest import mock

        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
                "jdlite.manager.config_dir", return_value=Path(tmp) / "config"):
            archive = Path(tmp) / "payload.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("hello.txt", b"payload")
            settings = Settings(download_dir=tmp, auto_extract=True,
                                extract_delete_archive=True, extract_subfolder=False)
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            manager._running = False
            try:
                package = manager.add_package("Plain")
                link = manager.add_link(package, url="https://example.invalid/payload.zip",
                                        name="payload.zip", size=archive.stat().st_size)
                link.path = str(archive)
                link.state = State.FINISHED
                manager._on_done(package, link, str(archive), archive.stat().st_size, {})
                for thread in list(manager._archive_pool):
                    thread.join(timeout=30)
                manager.tick()
                self.assertTrue((Path(tmp) / "hello.txt").is_file())
                self.assertFalse(archive.exists())
                self.assertEqual(link.path, str(Path(tmp)),
                                 "without a subfolder the row points at the payload folder")
            finally:
                manager.shutdown()

            restored_manager = DownloadManager(
                settings, AccountStore(Path(tmp) / "accounts.json"), StatsTracker())
            try:
                restored = restored_manager.lookup(link.uid)[1]
                self.assertEqual(restored.state, State.FINISHED,
                                 "a deleted archive must not reload as Offline")
            finally:
                restored_manager.shutdown()

    def test_missing_host_error_state(self):
        from jdlite.accounts import AccountStore
        from jdlite.manager import DownloadManager
        from jdlite.stats import StatsTracker

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            settings = Settings(download_dir=tmp)
            settings.retries = 0
            manager = DownloadManager(settings, AccountStore(Path(tmp) / "accounts.json"),
                                      StatsTracker())
            package = manager.add_package("bad")
            link = manager.add_link(package, url=server.url("/missing"), name="missing.bin")
            manager.start_all()
            deadline = time.time() + 15
            while time.time() < deadline:
                manager.tick()
                state = manager.lookup(link.uid)[1].state
                if state == State.FAILED:
                    break
                time.sleep(0.05)
            self.assertEqual(manager.lookup(link.uid)[1].state, State.FAILED)
            manager.shutdown()


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
