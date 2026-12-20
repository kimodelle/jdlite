"""Integration tests for the analyser, yt-dlp engine and archive extraction."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

TMP = Path(tempfile.mkdtemp(prefix="jdlite-integration-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(TMP / "cache"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.archive import extract_archive, missing_tool_packages  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.engine_ytdlp import (  # noqa: E402
    YtdlpJob,
    describe_media,
    playlist_entries,
    redacted_command,
)
from jdlite.engines import JobError, JobOptions  # noqa: E402
from jdlite.extractor import Analyzer  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402

from server import LocalServer  # noqa: E402

PAYLOAD = bytes(range(256)) * 1024
PAGE = b"""<html><head><title>Gallery</title></head><body>
<a href="/file.bin">a</a>
<a href="/clip.mp4">b</a>
<a href="/archive.zip">c</a>
<a href="/style.css">skip</a>
</body></html>"""

NEWS_PAGE = b"""<html><head><title>News</title></head><body>
<a href="/article">story</a>
</body></html>"""

ARTICLE_PAGE = b"""<html><head><title>Article</title></head><body>
<a href="/clip.mp4">video</a>
<a href="/file.bin">file</a>
</body></html>"""

EMPTY_ARTICLE = b"""<html><head><title>Empty</title></head><body>
<p>This article has no video.</p>
</body></html>"""

FOUR_ARTICLES = b"""<html><head><title>Videos</title></head><body>
<a href="/video/article-1">one</a>
<a href="/video/article-2">two</a>
<a href="/video/article-3">three</a>
<a href="/video/article-4">four</a>
</body></html>"""

WATCH_ARTICLE = b"""<html><head><title>Player article</title></head><body>
<a href="/watch/media">watch</a>
</body></html>"""

NAV_ARTICLE = b"""<html><head><title>Player page</title></head><body>
<a href="/nav">navigation</a>
</body></html>"""

THREE_ARTICLES_AND_WATCH = b"""<html><head><title>Mixed page</title></head><body>
<a href="/article-1">one</a>
<a href="/article-2">two</a>
<a href="/article-3">three</a>
<a href="/watch/media">watch</a>
</body></html>"""

FAKE_YTDLP = """#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if "-J" in args:
    print('{"title": "Fake Song", "ext": "m4a", "uploader": "Nobody", "duration": 65}')
    sys.exit(0)
if "--version" in args:
    print("2026.01.01")
    sys.exit(0)
dest = args[args.index("-o") + 1]
if os.environ.get("JDLITE_FAKE_FAIL"):
    print("ERROR: video unavailable", flush=True)
    sys.exit(1)
data = b"fake-media" * 1024
print("@@JDLITE@@1024|%d|1024.0|3" % len(data), flush=True)
with open(dest, "wb") as handle:
    handle.write(data)
print("@@JDLITE@@%d|%d|1024.0|0" % (len(data), len(data)), flush=True)
"""

FAIL_YTDLP = """#!/usr/bin/env python3
import sys
print("ERROR: video unavailable", flush=True)
sys.exit(1)
"""


def make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def make_probe_binary(path: Path, info: dict | None, calls: Path,
                      error: str = "") -> Path:
    """A yt-dlp stub that records invocations and returns one metadata dict."""
    body = (f"print({json.dumps(info)!r})\n" if info is not None else
            f"print({error!r}, file=sys.stderr)\n")
    script = f'''#!/usr/bin/env python3
import pathlib, sys
calls = pathlib.Path({str(calls)!r})
with calls.open("a", encoding="utf-8") as handle:
    handle.write("x")
{body}sys.exit({0 if info is not None else 1})
'''
    return make_executable(path, script)


def probe_calls(calls: Path) -> int:
    return len(calls.read_text()) if calls.exists() else 0


def probe_urls(calls: Path) -> list[str]:
    return calls.read_text().splitlines() if calls.exists() else []


def make_media_binary(path: Path, info: dict, calls: Path,
                      payload: bytes = b"downloaded-video") -> Path:
    """A yt-dlp stub that returns metadata and writes a real download."""
    script = f'''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
if "-J" in args:
    with pathlib.Path({str(calls)!r}).open("a", encoding="utf-8") as handle:
        handle.write(args[-1] + chr(10))
    print({json.dumps(info)!r})
    sys.exit(0)
output = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
with open(output, "wb") as handle:
    handle.write({payload!r})
'''
    return make_executable(path, script)


def ytdlp_module_available() -> bool:
    try:
        import yt_dlp  # noqa: F401
    except Exception:
        return False
    return True


class AnalyzerTest(unittest.TestCase):
    def test_page_crawl_and_probe(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD, page=PAGE) as server:
            settings = Settings(download_dir=tmp)
            accounts = AccountStore(Path(tmp) / "accounts.json")
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(settings, accounts, lambda kind, **p: events.append((kind, p)))
            analyzer.run([server.url("/page"), server.url("/file.bin")])

            packages = [payload for kind, payload in events if kind == "package"]
            candidates = [payload["candidate"] for kind, payload in events if kind == "link"]
            names = {candidate.name for candidate in candidates}
            self.assertTrue(any(p.get("name") == "Gallery" for p in packages),
                            f"titles: {[p.get('name') for p in packages]}")
            self.assertIn("file.bin", names)
            self.assertIn("clip.mp4", names)
            self.assertIn("archive.zip", names)
            self.assertNotIn("style.css", names)
            sized = [c for c in candidates if c.name == "clip.mp4"]
            self.assertTrue(sized and sized[0].size == len(PAYLOAD))
            self.assertTrue(all(c.host for c in candidates))

    def test_huggingface_package_names_use_repo_and_stay_separate(self):
        from jdlite.net import Probe
        from jdlite.plugins import fallback_package_name, huggingface_package_name

        # Underscores and route prefixes must not collide after sanitizing.
        self.assertEqual(
            huggingface_package_name("https://huggingface.co/a_b/c"),
            "a_b - c")
        self.assertEqual(
            huggingface_package_name("https://huggingface.co/a/b_c"),
            "a - b_c")
        self.assertEqual(
            huggingface_package_name("https://huggingface.co/datasets_x/y"),
            "datasets_x - y")
        self.assertEqual(
            huggingface_package_name("https://huggingface.co/datasets/x/y"),
            "datasets - x - y")
        self.assertEqual(
            huggingface_package_name(
                "https://huggingface.co/../../etc/passwd"), "")
        self.assertEqual(
            huggingface_package_name("https://huggingface.co/audio/something"),
            "")
        self.assertEqual(
            huggingface_package_name(
                "https://huggingface.co/kernels/amd/aiter-flash-attn"),
            "kernels - amd - aiter-flash-attn")
        self.assertEqual(
            huggingface_package_name(
                "https://huggingface.co/kernels/amd/aiter-flash-attn-ck"),
            "kernels - amd - aiter-flash-attn-ck")
        self.assertEqual(
            huggingface_package_name(
                "https://huggingface.co/containers/meilisearch/meilisearch"),
            "containers - meilisearch - meilisearch")
        self.assertEqual(
            huggingface_package_name("https://huggingface.co/hardware/a10"), "")
        self.assertEqual(
            huggingface_package_name("https://huggingface.co/inference/models"),
            "")
        self.assertEqual(
            huggingface_package_name(
                "https://huggingface.co/front/build/kube-5b43259/index.js"),
            "")
        self.assertEqual(
            huggingface_package_name(
                "https://huggingface.co/avatars/600997fb731233b499672cbd.svg"),
            "")

        page_urls = [
            "https://huggingface.co/acme/model-one",
            "https://huggingface.co/acme/model-two/tree/main/subdir",
            "https://huggingface.co/datasets/acme/data-one",
            "https://huggingface.co/spaces/acme/demo",
            "https://huggingface.co/kernels/amd/aiter-flash-attn",
            "https://huggingface.co/kernels/amd/aiter-flash-attn-ck",
            "https://huggingface.co/containers/meilisearch/meilisearch",
            "https://hf.co/acme/short-model",
        ]
        resolve_one = (
            "https://huggingface.co/acme/model-one/resolve/main/weights.bin")
        resolve_two = (
            "https://huggingface.co/acme/model-two/resolve/main/weights.bin")
        resolve_three = (
            "https://huggingface.co/kernels/amd/aiter-flash-attn/resolve/main/kernel.bin")
        resolve_four = (
            "https://huggingface.co/containers/meilisearch/meilisearch/resolve/main/config.json")
        expected = {
            page_urls[0]: "acme - model-one",
            page_urls[1]: "acme - model-two",
            page_urls[2]: "datasets - acme - data-one",
            page_urls[3]: "spaces - acme - demo",
            page_urls[4]: "kernels - amd - aiter-flash-attn",
            page_urls[5]: "kernels - amd - aiter-flash-attn-ck",
            page_urls[6]: "containers - meilisearch - meilisearch",
            page_urls[7]: "acme - short-model",
            resolve_one: "acme - model-one",
            resolve_two: "acme - model-two",
            resolve_three: "kernels - amd - aiter-flash-attn",
            resolve_four: "containers - meilisearch - meilisearch",
        }
        listing_urls = [
            "https://huggingface.co/models?search=gpt2",
            "https://huggingface.co/models?search=bert",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(download_dir=tmp)
            settings.use_ytdlp_extractors = False
            settings.ytdlp_probe = False
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(
                settings, AccountStore(Path(tmp) / "accounts.json"),
                lambda kind, **payload: events.append((kind, payload)))

            def fake_probe(url, referer=""):
                binary = "/resolve/" in url
                return Probe(
                    url=url, status=200,
                    content_type=("application/octet-stream" if binary
                                  else "text/html"),
                    size=128 if binary else 0, ranges=True)

            with patch.object(analyzer, "_probe", side_effect=fake_probe), \
                    patch.object(
                        analyzer, "_crawl",
                        return_value=("Scraped Title", [], [], [], [])):
                analyzer.run(list(expected) + listing_urls)

            names_by_source: dict[str, set[str]] = {}
            for kind, payload in events:
                if kind == "package":
                    source = str(payload.get("source"))
                    names_by_source.setdefault(source, set()).add(
                        str(payload.get("name")))
            for url, name in expected.items():
                self.assertEqual(names_by_source.get(url), {name})
            all_names = {name for names in names_by_source.values()
                         for name in names}
            self.assertNotIn("huggingface.co", all_names)
            self.assertNotIn("Scraped Title", all_names)
            listing_names = [next(iter(names_by_source[url]))
                             for url in listing_urls]
            self.assertEqual(
                listing_names,
                [fallback_package_name(url) for url in listing_urls])
            self.assertNotEqual(listing_names[0], listing_names[1])
            self.assertNotIn("Models", " ".join(listing_names))

            # Moving Hugging Face repositories creates separate folders.
            resolve_urls = (resolve_one, resolve_two,
                            resolve_three, resolve_four)
            candidates = {
                str(payload.get("key")): payload["candidate"]
                for kind, payload in events
                if kind == "link" and payload.get("key") in resolve_urls
            }
            self.assertEqual(set(candidates), set(resolve_urls))
            with patch.object(
                    DownloadManager, "_store_path",
                    return_value=Path(tmp) / "downloads.json"):
                manager = DownloadManager(
                    settings, AccountStore(Path(tmp) / "accounts.json"),
                    StatsTracker())
                try:
                    for key, candidate in candidates.items():
                        manager.add_from_grab(
                            next(iter(names_by_source[key])),
                            [{"url": candidate.url, "name": candidate.name,
                              "size": candidate.size, "host": candidate.host,
                              "engine": candidate.engine,
                              "comment": candidate.comment,
                              "referer": candidate.referer,
                              "meta": candidate.meta}])
                    folders = {
                        Path(link.path).parent.name
                        for _package, link in manager.iter_links()
                    }
                    self.assertEqual(
                        folders,
                        {"acme - model-one", "acme - model-two",
                         "kernels - amd - aiter-flash-attn",
                         "containers - meilisearch - meilisearch"})
                finally:
                    manager.shutdown()

    def test_huggingface_blob_page_links_are_not_file_downloads(self):
        from jdlite.net import Probe
        from jdlite.plugins import is_huggingface_page_link

        page_links = [
            "https://huggingface.co/acme/model/blob/main/config.json",
            "https://huggingface.co/datasets/acme/data/blob/main/config.json",
            "https://hf.co/containers/acme/app/blob/main/config.json",
            "https://huggingface.co/acme/model/commits/main/config.json",
            "https://huggingface.co/acme/model/blame/main/config.json",
            "https://huggingface.co/acme/model/edit/main/config.json",
            "https://huggingface.co/acme/model/delete/main/config.json",
            "https://huggingface.co/acme/model/tree/main/dir.json",
        ]
        for url in page_links:
            self.assertTrue(is_huggingface_page_link(url), url)
        for url in (
            "https://huggingface.co/acme/model/resolve/main/config.json",
            "https://huggingface.co/acme/model/raw/main/config.json",
            "https://example.com/acme/model/blob/main/config.json",
            "https://huggingface.co/hardware/a10",
        ):
            self.assertFalse(is_huggingface_page_link(url), url)

        base = "https://huggingface.co/acme/model"
        blob_model = f"{base}/blob/main/config.json"
        resolve_model = f"{base}/resolve/main/config.json?download=true"
        raw_model = f"{base}/raw/main/config.json"
        blob_dataset = (
            "https://huggingface.co/datasets/acme/data/blob/main/config.json")
        resolve_dataset = (
            "https://huggingface.co/datasets/acme/data/resolve/main/config.json?download=true")
        viewer_links = "".join(
            f'<a href="{base}/{route}/main/config.json">{route}</a>'
            for route in ("commits", "blame", "edit", "delete"))
        tree_page = (
            "<html><head><title>acme/model at main</title></head><body>"
            f'<a href="{blob_model}">view model file</a>'
            f'<a href="{resolve_model}">download model file</a>'
            f'<a href="{blob_dataset}">view dataset file</a>'
            f'<a href="{resolve_dataset}">download dataset file</a>'
            f"{viewer_links}</body></html>"
        ).encode()
        blob_page = (
            "<html><head><title>config.json at main</title></head><body>"
            f'<a href="{blob_model}">view</a>'
            f'<a href="{resolve_model}">download</a>'
            f'<a href="{raw_model}">raw</a>'
            f"{viewer_links}</body></html>"
        ).encode()
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                PAYLOAD, pages={"/tree": tree_page, "/blob": blob_page}) as server:
            settings = Settings(download_dir=tmp)
            settings.use_ytdlp_extractors = False
            settings.ytdlp_probe = False
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(
                settings, AccountStore(Path(tmp) / "accounts.json"),
                lambda kind, **payload: events.append((kind, payload)))

            def fake_probe(url, referer=""):
                if url.startswith(server.base):
                    return Probe(url=url, status=200, content_type="text/html",
                                 size=1024)
                return Probe(url=url, status=200, size=64)

            with patch.object(analyzer, "_probe", side_effect=fake_probe):
                analyzer.run([server.url("/tree"), server.url("/blob")])
            urls_by_key: dict[str, set[str]] = {}
            for kind, payload in events:
                if kind == "link":
                    urls_by_key.setdefault(str(payload.get("key")), set()).add(
                        payload["candidate"].url)
            self.assertEqual(urls_by_key.get(server.url("/tree")),
                             {resolve_model, resolve_dataset})
            self.assertEqual(urls_by_key.get(server.url("/blob")),
                             {resolve_model, raw_model})

    def test_huggingface_tree_page_includes_all_resolve_file_links(self):
        base = "https://huggingface.co/acme/model"
        resolve_files = (
            "model.safetensors", "merges.txt", "tf_model.h5", "config.json")
        file_links = []
        for name in resolve_files:
            file_links.extend([
                f'<a href="{base}/resolve/main/{name}?download=true">download</a>',
                f'<a href="{base}/blob/main/{name}">view</a>',
                f'<a href="{base}/edit/main/{name}">edit</a>',
            ])
        tree_page = (
            "<html><head><title>acme/model at main</title></head><body>"
            + "".join(file_links) + "</body></html>"
        ).encode()
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                PAYLOAD, pages={"/tree": tree_page}) as server:
            analyzer = Analyzer(
                Settings(download_dir=tmp),
                AccountStore(Path(tmp) / "accounts.json"),
                lambda *args, **kwargs: None)
            _title, links, _probe, _embeds, _explicit = analyzer._crawl(
                server.url("/tree"))
            expected = {
                f"{base}/resolve/main/{name}?download=true"
                for name in resolve_files
            }
            self.assertEqual(set(links), expected)

    def test_untitled_pages_get_unique_url_based_package_names(self):
        page = b"<html><body>No title on this page.</body></html>"
        host_titled = b"<html><head><title>127.0.0.1</title></head><body>"
        host_titled += b"Host name is not a page name.</body></html>"
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                PAYLOAD, pages={"/first": page, "/second": page,
                                "/search": page,
                                "/host-title": host_titled}) as server:
            settings = Settings(download_dir=tmp)
            settings.use_ytdlp_extractors = False
            settings.ytdlp_probe = False
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(
                settings, AccountStore(Path(tmp) / "accounts.json"),
                lambda kind, **payload: events.append((kind, payload)))
            urls = [
                server.url("/first"),
                server.url("/second"),
                server.url("/search?id=1"),
                server.url("/search?id=2"),
                server.url("/host-title"),
            ]
            analyzer.run(urls)
            names_by_source: dict[str, set[str]] = {}
            for kind, payload in events:
                if kind == "package":
                    source = str(payload.get("source"))
                    names_by_source.setdefault(source, set()).add(
                        str(payload.get("name")))
            final = {url: next(iter(names_by_source[url])) for url in urls}
            self.assertEqual(
                len(set(final.values())), len(urls),
                "each untitled page must get its own folder name")
            self.assertIn("first", final[urls[0]])
            self.assertIn("second", final[urls[1]])
            self.assertTrue(final[urls[2]].startswith("127.0.0.1_search_"))
            self.assertNotEqual(final[urls[2]], final[urls[3]])
            self.assertTrue(final[urls[4]].startswith("127.0.0.1_host-title_"))

    def test_player_script_media_is_scraped_from_a_page(self):
        page = (b'<html><head><title>Player</title>'
                b'<script>var player={file:"\\/hls\\/master.m3u8",'
                b'dash:"\\/dash\\/manifest.mpd"};</script></head>'
                b'<body><video data-video-src="/stream/extensionless"></video>'
                b'</body></html>')
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD, page=page) as server:
            settings = Settings(download_dir=tmp)
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(settings, AccountStore(Path(tmp) / "accounts.json"),
                                lambda kind, **p: events.append((kind, p)))
            analyzer.run([server.url("/page")])
            found = {p["candidate"].url: p["candidate"]
                     for kind, p in events if kind == "link"}
            self.assertIn(server.url("/hls/master.m3u8"), found)
            self.assertIn(server.url("/dash/manifest.mpd"), found)
            self.assertIn(server.url("/stream/extensionless"), found)
            self.assertEqual(found[server.url("/hls/master.m3u8")].engine, "ytdlp")
            self.assertEqual(found[server.url("/dash/manifest.mpd")].engine, "ytdlp")
            self.assertEqual(found[server.url("/stream/extensionless")].engine,
                             "ytdlp")
            self.assertEqual(found[server.url("/hls/master.m3u8")].name, "master")
            self.assertEqual(found[server.url("/dash/manifest.mpd")].name, "manifest")
            binary = make_media_binary(
                Path(tmp) / "yt-dlp", {"title": "Manifest", "ext": "mp4",
                                       "formats": [{"ext": "mp4"}]},
                Path(tmp) / "calls")
            job = YtdlpJob(
                found[server.url("/hls/master.m3u8")].url,
                JobOptions(dest=Path(tmp) / "downloads" / "master",
                           ytdlp_path=str(binary)))
            result = job.run()
            self.assertEqual(Path(result.path).read_bytes(), b"downloaded-video")
            self.assertEqual(Path(result.path), Path(tmp) / "downloads" / "master.mp4")

    def test_media_domain_article_falls_back_to_its_page_crawler(self):
        page = (b'<html><head><title>Article</title></head><body>'
                b'<video src="/clip.mp4"></video></body></html>')
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            target = "https://media.invalid/article"
            binary = make_probe_binary(
                Path(tmp) / "yt-dlp",
                {"title": "Article", "url": target, "ext": "unknown_video",
                 "direct": True, "_type": "video"},
                calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            with LocalServer(PAYLOAD, pages={"/article": page}) as server:
                root = server.url("/article")
                events: list[tuple[str, dict]] = []
                analyzer = Analyzer(
                    settings, AccountStore(Path(tmp) / "accounts.json"),
                    lambda kind, **p: events.append((kind, p)))
                with patch("jdlite.extractor.is_media_site",
                           side_effect=lambda url: url == root), \
                        patch("jdlite.extractor.extractor_for",
                              return_value="MediaIE"):
                    analyzer.run([root])
            candidates = [p["candidate"] for kind, p in events if kind == "link"]
            self.assertEqual([candidate.url for candidate in candidates],
                             [server.url("/clip.mp4")])
            self.assertEqual(probe_calls(calls), 1)

    def test_media_domain_login_error_falls_back_to_page_media(self):
        page = (b'<html><head><title>Article</title></head><body>'
                b'<video src="/clip.mp4"></video></body></html>')
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                       error="ERROR: login required")
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            with LocalServer(PAYLOAD, pages={"/article": page},
                             set_cookie="session=abc; Path=/") as server:
                root = server.url("/article")
                events: list[tuple[str, dict]] = []
                analyzer = Analyzer(
                    settings, AccountStore(Path(tmp) / "accounts.json"),
                    lambda kind, **p: events.append((kind, p)))
                with patch("jdlite.extractor.is_media_site",
                           side_effect=lambda url: url == root):
                    analyzer.run([root])
            candidates = [p["candidate"] for kind, p in events if kind == "link"]
            self.assertEqual([candidate.url for candidate in candidates],
                             [server.url("/clip.mp4")])
            self.assertEqual(candidates[0].referer, root)
            self.assertEqual(
                [(item["name"], item["value"]) for item in candidates[0].meta["cookies"]],
                [("session", "abc")])
            self.assertFalse(any(candidate.engine == "ytdlp" and
                                 candidate.availability == "offline"
                                 for candidate in candidates))

    def test_metadata_probe_reuses_page_referer_and_cookies(self):
        page = b'<html><head><title>Gate</title></head><body>player</body></html>'
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                PAYLOAD, pages={"/outer": page, "/player": page},
                set_cookie="session=abc; Path=/") as server:
            analyzer = Analyzer(
                Settings(download_dir=tmp), AccountStore(Path(tmp) / "accounts.json"),
                lambda kind, **payload: None)
            outer = server.url("/outer")
            player = server.url("/player")
            analyzer._crawl(outer)
            with patch("jdlite.extractor.media_metadata",
                       side_effect=JobError("yt-dlp: login required")) as probe:
                analyzer._probe_media(player, referer=outer)
            options = probe.call_args.args[1]
            self.assertEqual(options.headers.get("Referer"), outer)
            self.assertEqual(
                [(item["name"], item["value"]) for item in options.cookie_entries],
                [("session", "abc")])

    def test_negative_metadata_probe_retries_after_cookie_is_learned(self):
        page = b'<html><head><title>Gate</title></head><body>player</body></html>'
        info = {"title": "Unlocked", "ext": "mp4", "formats": [{"ext": "mp4"}]}
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                PAYLOAD, pages={"/outer": page, "/player": page},
                set_cookie="session=abc; Path=/") as server:
            analyzer = Analyzer(
                Settings(download_dir=tmp), AccountStore(Path(tmp) / "accounts.json"),
                lambda kind, **payload: None)
            outer = server.url("/outer")
            player = server.url("/player")
            with patch("jdlite.extractor.media_metadata",
                       side_effect=[JobError("yt-dlp: login required"), info]) as probe:
                self.assertIsNone(analyzer._probe_media(player))
                analyzer._crawl(outer)  # learns the session cookie
                self.assertEqual(analyzer._probe_media(player, referer=outer), info)
            self.assertEqual(probe.call_count, 2)

    def test_embedded_player_page_is_crawled_for_media(self):
        outer = (b'<html><head><title>Outer</title></head><body>'
                 b'<iframe src="/player"></iframe></body></html>')
        player = (b'<html><head><title>Player</title></head><body>'
                  b'<video src="/media/clip.mp4"></video></body></html>')
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, pages={"/outer": outer, "/player": player}) as server:
            settings = Settings(download_dir=tmp)
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(settings, AccountStore(Path(tmp) / "accounts.json"),
                                lambda kind, **p: events.append((kind, p)))
            analyzer.run([server.url("/outer")])
            urls = {p["candidate"].url for kind, p in events if kind == "link"}
            self.assertIn(server.url("/media/clip.mp4"), urls)

    def test_embedded_chain_respects_total_budget(self):
        pages = {"/node0": b'<html><title>0</title><body>'
                           b'<iframe src="/node1"></iframe></body></html>'}
        for index in range(1, 36):
            if index == 35:
                body = b'<video src="/media/clip.mp4"></video>'
            else:
                body = f'<iframe src="/node{index + 1}"></iframe>'.encode()
            pages[f"/node{index}"] = (
                b'<html><head><title>Node</title></head><body>' + body +
                b'</body></html>')
        events: list[tuple[str, dict]] = []
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, pages=pages) as server:
            analyzer = Analyzer(
                Settings(download_dir=tmp), AccountStore(Path(tmp) / "accounts.json"),
                lambda kind, **payload: events.append((kind, payload)))
            analyzer.run([server.url("/node0")])
            candidates = [payload["candidate"] for kind, payload in events
                          if kind == "link"]
            self.assertNotIn(server.url("/media/clip.mp4"),
                             {candidate.url for candidate in candidates})
            self.assertEqual(analyzer._embed_count, 32)

    def test_embedded_player_crawl_is_capped_per_page(self):
        frames = "".join(f'<iframe src="/p{index}"></iframe>'
                         for index in range(1, 11))
        pages = {"/outer": f'<html><head><title>Many</title></head><body>{frames}'
                            f'</body></html>'.encode()}
        for index in range(1, 11):
            pages[f"/p{index}"] = (f'<html><head><title>P{index}</title></head>'
                                    f'<body><video src="/clip{index}.mp4"></video>'
                                    f'</body></html>').encode()
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, pages=pages) as server:
            settings = Settings(download_dir=tmp)
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(settings, AccountStore(Path(tmp) / "accounts.json"),
                                lambda kind, **p: events.append((kind, p)))
            analyzer.run([server.url("/outer")])
            urls = {p["candidate"].url for kind, p in events if kind == "link"}
            for index in range(1, 9):
                self.assertIn(server.url(f"/clip{index}.mp4"), urls)
            self.assertTrue(not any(f"/clip{index}.mp4" in url for index in (9, 10)
                                    for url in urls))

    def test_embedded_player_receives_the_outer_page_referer(self):
        outer = (b'<html><head><title>Outer</title></head><body>'
                 b'<iframe src="/player"></iframe></body></html>')
        player = (b'<html><head><title>Player</title></head><body>'
                  b'<video src="/media/clip.mp4"></video></body></html>')
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, pages={"/outer": outer, "/player": player},
                            require_referer="/player") as server:
            settings = Settings(download_dir=tmp)
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(settings, AccountStore(Path(tmp) / "accounts.json"),
                                lambda kind, **p: events.append((kind, p)))
            root = server.url("/outer")
            analyzer.run([root])
            urls = {p["candidate"].url for kind, p in events if kind == "link"}
            self.assertIn(server.url("/media/clip.mp4"), urls)
            self.assertEqual(server.handler.seen_referer, root)

    def test_container_file(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            container = Path(tmp) / "links.txt"
            container.write_text(
                f"# a comment\n{server.url('/file.bin')}\n{server.url('/clip.mp4')}\n",
                encoding="utf-8",
            )
            settings = Settings(download_dir=tmp)
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(settings, AccountStore(Path(tmp) / "a.json"),
                                lambda kind, **p: events.append((kind, p)))
            analyzer.run([str(container)])
            names = {p["candidate"].name for kind, p in events if kind == "link"}
            self.assertIn("file.bin", names)
            self.assertIn("clip.mp4", names)

    def test_media_failure_stays_a_media_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = make_executable(Path(tmp) / "yt-dlp", FAIL_YTDLP)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            events: list[tuple[str, dict]] = []
            analyzer = Analyzer(settings, AccountStore(Path(tmp) / "accounts.json"),
                                lambda kind, **p: events.append((kind, p)))
            analyzer.run(["https://www.youtube.com/watch?v=abc123"])
            candidates = [p["candidate"] for kind, p in events if kind == "link"]
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0].engine, "ytdlp",
                             "a failed probe must not turn into an HTML download")
            self.assertEqual(candidates[0].availability, "offline")
            self.assertIn("media check failed", candidates[0].comment)

    def test_unreachable_host(self):
        settings = Settings(download_dir=str(TMP))
        events: list[tuple[str, dict]] = []
        analyzer = Analyzer(settings, AccountStore(TMP / "a.json"),
                            lambda kind, **p: events.append((kind, p)))
        analyzer.run(["http://127.0.0.1:9/nothing.bin"])
        candidates = [p["candidate"] for kind, p in events if kind == "link"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].availability, "unknown")
        self.assertIn("unreachable", candidates[0].comment)


class YtdlpProbeTest(unittest.TestCase):
    def _run(self, settings: Settings, urls: list[str]) -> list[tuple[str, dict]]:
        events: list[tuple[str, dict]] = []
        analyzer = Analyzer(settings,
                            AccountStore(Path(settings.download_dir) / "accounts.json"),
                            lambda kind, **payload: events.append((kind, payload)))
        analyzer.run(urls)
        return events

    @staticmethod
    def _candidates(events: list[tuple[str, dict]]):
        return [payload["candidate"] for kind, payload in events if kind == "link"]

    def test_probe_routes_unlisted_page_to_ytdlp(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Probe Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}],
                    "webpage_url": "https://probe.invalid/watch/1"}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            events = self._run(settings, ["https://probe.invalid/watch/1"])
            candidates = self._candidates(events)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0].engine, "ytdlp")
            self.assertEqual(candidates[0].name, "Probe Clip.mp4")
            self.assertTrue(any(kind == "package" and payload.get("name") == "Probe Clip"
                                for kind, payload in events))
            self.assertEqual(probe_calls(calls), 1)

    def test_repeat_grab_uses_probe_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Cached Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            url = "https://probe.invalid/watch/cache"
            self._run(settings, [url])
            second = self._run(settings, [url])
            self.assertEqual(probe_calls(calls), 1,
                             "the repeat grab spawned yt-dlp again")
            self.assertEqual([candidate.engine for candidate in self._candidates(second)],
                             ["ytdlp"])

    def test_probe_failure_keeps_the_crawler(self):
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, page=PAGE) as server:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                       error="ERROR: Unsupported URL")
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            events = self._run(settings, [server.url("/page")])
            names = {candidate.name for candidate in self._candidates(events)}
            self.assertIn("clip.mp4", names)
            self.assertIn("file.bin", names)
            self.assertEqual(probe_calls(calls), 1)

    def test_direct_file_skips_the_probe(self):
        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            calls = Path(tmp) / "calls"
            info = {"title": "Should not run", "ext": "bin",
                    "formats": [{"ext": "bin"}]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            events = self._run(settings, [server.url("/file.bin")])
            candidates = self._candidates(events)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0].engine, "http")
            self.assertEqual(candidates[0].name, "file.bin")
            self.assertEqual(probe_calls(calls), 0)

    def test_probe_expands_playlists(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"_type": "playlist", "title": "Probe List", "entries": [
                {"url": "https://probe.invalid/one", "title": "One", "ext": "mp4"},
                {"url": "https://probe.invalid/two", "title": "Two", "ext": "webm"},
            ]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True, expand_playlists=True)
            events = self._run(settings, ["https://probe.invalid/list/1"])
            candidates = self._candidates(events)
            self.assertEqual([candidate.name for candidate in candidates],
                             ["One.mp4", "Two.mp4"])
            self.assertTrue(all(candidate.engine == "ytdlp" for candidate in candidates))
            self.assertTrue(any(kind == "package" and payload.get("name") == "Probe List"
                                for kind, payload in events))
            self.assertEqual(probe_calls(calls), 1)

    def test_playlist_manifest_entry_gets_a_download_extension(self):
        info = {"_type": "playlist", "title": "Manifest List", "entries": [
            {"url": "https://probe.invalid/manifest-entry", "title": "Manifest",
             "ext": "m3u8"},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True, expand_playlists=True)
            events = self._run(settings, ["https://probe.invalid/list/1"])
            candidates = self._candidates(events)
            self.assertEqual([candidate.name for candidate in candidates], ["Manifest"])
            download = make_media_binary(
                Path(tmp) / "yt-dlp-download",
                {"title": "Manifest", "ext": "mp4", "formats": [{"ext": "mp4"}]},
                Path(tmp) / "download-calls")
            job = YtdlpJob(
                candidates[0].url,
                JobOptions(dest=Path(tmp) / "downloads" / "manifest",
                           ytdlp_path=str(download)))
            result = job.run()
            self.assertEqual(Path(result.path), Path(tmp) / "downloads" / "manifest.mp4")
            self.assertEqual(Path(result.path).read_bytes(), b"downloaded-video")

    def test_probe_routes_a_container_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Container Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            container = Path(tmp) / "links.txt"
            container.write_text("https://probe.invalid/watch/container\n",
                                 encoding="utf-8")
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            events = self._run(settings, [str(container)])
            candidates = self._candidates(events)
            self.assertEqual([candidate.engine for candidate in candidates], ["ytdlp"])
            self.assertEqual(candidates[0].name, "Container Clip.mp4")
            self.assertEqual(probe_calls(calls), 1)

    def test_probe_routes_a_crawled_page_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Page Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            script = f'''#!/usr/bin/env python3
import pathlib, sys
calls = pathlib.Path({str(calls)!r})
with calls.open("a", encoding="utf-8") as handle:
    handle.write("x")
if sys.argv[-1].endswith("/media-page"):
    print({json.dumps(info)!r})
    sys.exit(0)
print("ERROR: Unsupported URL", file=sys.stderr)
sys.exit(1)
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            page = (b'<html><head><title>Links</title></head><body>'
                    b'<a href="/media-page">watch</a></body></html>')
            with LocalServer(PAYLOAD, page=page) as server:
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                    ytdlp_probe=True, grab_all_page_links=True)
                events = self._run(settings, [server.url("/page")])
                candidates = self._candidates(events)
                probed = [candidate for candidate in candidates
                          if candidate.engine == "ytdlp"]
                self.assertEqual(len(probed), 1)
                self.assertTrue(probed[0].url.endswith("/media-page"))
                self.assertEqual(probed[0].name, "Page Clip.mp4")
                self.assertEqual(probe_calls(calls), 2)

    def test_probe_skips_assets_and_finds_default_page_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Page Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            script = f'''#!/usr/bin/env python3
import pathlib, sys
calls = pathlib.Path({str(calls)!r})
with calls.open("a", encoding="utf-8") as handle:
    handle.write("x")
if sys.argv[-1].endswith("/media-page"):
    print({json.dumps(info)!r})
    sys.exit(0)
print("ERROR: Unsupported URL", file=sys.stderr)
sys.exit(1)
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            page = (b'<html><head><title>Links</title></head><body>'
                    b'<a href="/style.css">style</a>'
                    b'<a href="/app.js">script</a>'
                    b'<a href="/media-page">watch</a></body></html>')
            with LocalServer(PAYLOAD, page=page) as server:
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                    ytdlp_probe=True)
                events = self._run(settings, [server.url("/page")])
                candidates = self._candidates(events)
                probed = [candidate for candidate in candidates
                          if candidate.engine == "ytdlp"]
                self.assertEqual(len(probed), 1)
                self.assertTrue(probed[0].url.endswith("/media-page"))
                self.assertEqual(probe_calls(calls), 2,
                                 "assets consumed the probe budget or the page link was missed")

    def test_probe_only_failures_restore_no_links_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                       error="ERROR: Unsupported URL")
            page = (b'<html><head><title>Empty Page</title></head><body>'
                    b'<a href="/other">other</a></body></html>')
            with LocalServer(PAYLOAD, page=page) as server:
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                    ytdlp_probe=True)
                events = self._run(settings, [server.url("/page")])
            statuses = [payload.get("text") for kind, payload in events
                        if kind == "status"]
            packages = [payload for kind, payload in events if kind == "package"]
            self.assertTrue(any("No downloadable links" in (text or "")
                                for text in statuses), statuses)
            self.assertEqual(packages[-1].get("comment"), "no links found")

    def test_probe_prioritizes_media_like_page_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Watch Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            script = f'''#!/usr/bin/env python3
import pathlib, sys
calls = pathlib.Path({str(calls)!r})
with calls.open("a", encoding="utf-8") as handle:
    handle.write("x")
if sys.argv[-1].endswith("/watch/media"):
    print({json.dumps(info)!r})
    sys.exit(0)
print("ERROR: Unsupported URL", file=sys.stderr)
sys.exit(1)
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            page = (b'<html><head><title>Navigation</title></head><body>'
                    b'<a href="/nav-one">1</a><a href="/nav-two">2</a>'
                    b'<a href="/nav-three">3</a>'
                    b'<a href="/watch/media">watch</a></body></html>')
            with LocalServer(PAYLOAD, page=page) as server:
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                    ytdlp_probe=True)
                events = self._run(settings, [server.url("/page")])
                candidates = self._candidates(events)
                probed = [candidate for candidate in candidates
                          if candidate.engine == "ytdlp"]
                self.assertEqual(len(probed), 1)
                self.assertTrue(probed[0].url.endswith("/watch/media"))
                self.assertLessEqual(probe_calls(calls), 3)

    def test_probe_cache_invalidated_when_binary_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary_path = Path(tmp) / "yt-dlp"
            first = {"title": "First Clip", "ext": "mp4",
                     "formats": [{"ext": "mp4"}]}
            second = {"title": "Second Clip With A Longer Name", "ext": "mp4",
                      "formats": [{"ext": "mp4"}]}
            make_probe_binary(binary_path, first, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary_path),
                                ytdlp_probe=True)
            url = "https://probe.invalid/watch/binary-change"
            self._run(settings, [url])
            make_probe_binary(binary_path, second, calls)
            events = self._run(settings, [url])
            self.assertEqual(probe_calls(calls), 2,
                             "a replaced yt-dlp binary reused stale metadata")
            self.assertEqual([candidate.name for candidate in self._candidates(events)],
                             ["Second Clip With A Longer Name.mp4"])

    def test_failed_probe_is_negatively_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                       error="ERROR: Unsupported URL")
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            url = "https://probe.invalid/watch/negative"
            self._run(settings, [url])
            self._run(settings, [url])
            self.assertEqual(probe_calls(calls), 1,
                             "a failed probe was spawned again")

    def test_generic_unknown_video_page_falls_back_to_crawler(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            # This is the shape yt-dlp's generic extractor returns for an
            # ordinary HTML page: direct, no formats, ext unknown_video.
            info = {"title": "Plain Page", "url": "https://probe.invalid/page",
                    "ext": "unknown_video", "direct": True, "_type": "video"}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            page = (b'<html><head><title>Plain</title></head><body>'
                    b'<a href="/clip.mp4">clip</a></body></html>')
            with LocalServer(PAYLOAD, page=page) as server:
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                    ytdlp_probe=True)
                events = self._run(settings, [server.url("/page")])
                candidates = self._candidates(events)
                self.assertFalse(any(candidate.engine == "ytdlp"
                                     for candidate in candidates))
                self.assertEqual([candidate.name for candidate in candidates],
                                 ["clip.mp4"])
                self.assertEqual(probe_calls(calls), 1)

    def test_non_media_json_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "No formats here"}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            events = self._run(settings, ["https://probe.invalid/watch/empty"])
            self.assertFalse(any(candidate.engine == "ytdlp"
                                 for candidate in self._candidates(events)))
            self.assertEqual(probe_calls(calls), 1)

    def test_probe_is_bounded_per_grab(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Bounded", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            urls = [f"https://probe{index}.invalid/watch" for index in range(4)]
            self._run(settings, urls)
            self.assertEqual(probe_calls(calls), 3,
                             "the per-grab probe limit was not enforced")

    def test_probe_is_off_by_default(self):
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, page=PAGE) as server:
            calls = Path(tmp) / "calls"
            info = {"title": "Should not run", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            events = self._run(settings, [server.url("/page")])
            candidates = self._candidates(events)
            names = {candidate.name for candidate in candidates}
            self.assertIn("clip.mp4", names)
            self.assertTrue(all(candidate.engine == "http" for candidate in candidates),
                            "a non-extractor page must stay on the HTTP crawler")
            self.assertEqual(probe_calls(calls), 0)

    @unittest.skipUnless(ytdlp_module_available(),
                         "yt-dlp Python package is not installed")
    def test_real_extractor_registry_routes_an_unlisted_site(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Real Extractor Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            events = self._run(
                settings,
                ["https://www.nytimes.com/video/world/2024/01/01/example.html"])
            candidates = self._candidates(events)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0].engine, "ytdlp")
            self.assertEqual(candidates[0].name, "Real Extractor Clip.mp4")
            self.assertEqual(probe_calls(calls), 1)

    def test_full_extractor_match_routes_a_root_to_ytdlp(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Niche Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            with patch("jdlite.extractor.extractor_for", return_value="NicheIE"):
                events = self._run(settings, ["https://niche.invalid/watch/1"])
            candidates = self._candidates(events)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0].engine, "ytdlp")
            self.assertEqual(candidates[0].name, "Niche Clip.mp4")
            self.assertIn("NicheIE extractor", candidates[0].comment)
            self.assertEqual(probe_calls(calls), 1)

    def test_matched_extractor_falls_back_to_the_crawler(self):
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, page=PAGE) as server:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                       error="ERROR: Unsupported URL")
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            page_url = server.url("/page")
            with patch("jdlite.extractor.extractor_for",
                       side_effect=lambda url: "NewsIE" if url == page_url else None):
                events = self._run(settings, [page_url])
            names = {candidate.name for candidate in self._candidates(events)}
            self.assertIn("clip.mp4", names)
            self.assertIn("file.bin", names)
            self.assertEqual(probe_calls(calls), 1)

    def test_matched_extractor_without_media_falls_back_to_the_crawler(self):
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, page=PAGE) as server:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp",
                                       {"title": "No formats here"}, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            page_url = server.url("/page")
            with patch("jdlite.extractor.extractor_for",
                       side_effect=lambda url: "NewsIE" if url == page_url else None):
                events = self._run(settings, [page_url])
            names = {candidate.name for candidate in self._candidates(events)}
            self.assertIn("clip.mp4", names)
            self.assertIn("file.bin", names)
            self.assertEqual(probe_calls(calls), 1)

    def test_extractor_container_link_drops_a_web_page_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                       error="ERROR: Unsupported URL")
            target = "https://news.invalid/article.html"
            container = Path(tmp) / "links.txt"
            container.write_text(target + "\n", encoding="utf-8")
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            with patch("jdlite.extractor.extractor_for", return_value="NewsIE"):
                events = self._run(settings, [str(container)])
            media = [candidate for candidate in self._candidates(events)
                     if candidate.engine == "ytdlp"]
            self.assertEqual([candidate.name for candidate in media], ["article"],
                             "a yt-dlp container link kept its .html suffix")
            self.assertEqual(probe_calls(calls), 0,
                             "container links keep their direct route")

    def test_failed_extractor_root_is_probed_only_once(self):
        with tempfile.TemporaryDirectory() as tmp, \
                LocalServer(PAYLOAD, page=PAGE) as server:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                       error="ERROR: Unsupported URL")
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                ytdlp_probe=True)
            page_url = server.url("/page")
            with patch("jdlite.extractor.extractor_for",
                       side_effect=lambda url: "NewsIE" if url == page_url else None):
                self._run(settings, [page_url])
            self.assertEqual(probe_calls(calls), 1,
                             "the failed extractor URL was probed a second time")

    def test_extractor_page_without_media_is_crawled_not_downloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages={"/page": NEWS_PAGE,
                                             "/article": ARTICLE_PAGE}) as server:
                target = server.url("/article")
                binary = make_probe_binary(
                    Path(tmp) / "yt-dlp",
                    {"title": "Article", "url": target, "ext": "unknown_video",
                     "direct": True, "_type": "video"},
                    calls)
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if url == target else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            candidates = self._candidates(events)
            self.assertFalse(any(candidate.engine == "ytdlp"
                                 for candidate in candidates),
                             "an extractor match alone must not become a job")
            self.assertNotIn(target, {candidate.url for candidate in candidates})
            self.assertEqual(sorted(candidate.name for candidate in candidates),
                             ["clip.mp4", "file.bin"],
                             "the article's media was not discovered")
            self.assertEqual(probe_calls(calls), 1)

    def test_extractor_page_with_media_downloads_through_ytdlp(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Real Extractor Clip", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            script = f'''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
calls = pathlib.Path({str(calls)!r})
with calls.open("a", encoding="utf-8") as handle:
    handle.write("x")
if "-J" in args:
    print({json.dumps(info)!r})
    sys.exit(0)
output = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
with open(output, "wb") as handle:
    handle.write(b"downloaded-video")
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            with LocalServer(PAYLOAD, pages={"/page": NEWS_PAGE,
                                             "/article": ARTICLE_PAGE}) as server:
                target = server.url("/article")
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if url == target else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
                candidates = self._candidates(events)
                self.assertEqual(len(candidates), 1,
                                 "a confirmed media page must not be mined as well")
                media = [candidate for candidate in candidates
                         if candidate.engine == "ytdlp"]
                self.assertEqual(len(media), 1)
                self.assertEqual(media[0].url, target)
                self.assertEqual(media[0].name, "Real Extractor Clip.mp4")
                self.assertIn("NewsIE extractor", media[0].comment)
                self.assertEqual(probe_calls(calls), 1,
                                 "the accepted metadata was probed twice")

                job = YtdlpJob(
                    target,
                    JobOptions(dest=Path(tmp) / "downloads" / "article",
                               ytdlp_path=str(binary)),
                    media=media[0].meta["media"])
                result = job.run()
                self.assertEqual(Path(result.path).read_bytes(), b"downloaded-video")
                self.assertEqual(probe_calls(calls), 2)

    def test_capped_player_with_logo_and_footer_still_downloads(self):
        player = (b'<html><head><title>Player</title></head><body>'
                  b'<a href="/nav">nav</a><a href="/footer">footer</a>'
                  b'<img src="/logo.png"></body></html>')
        pages = {"/page": FOUR_ARTICLES}
        for index in range(1, 5):
            pages[f"/video/article-{index}"] = player
        info = {"title": "Logo Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages=pages) as server:
                binary = make_media_binary(Path(tmp) / "yt-dlp", info, calls)
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if "/video/article-" in url else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
                media = [candidate for candidate in self._candidates(events)
                         if candidate.engine == "ytdlp"]
                self.assertEqual({candidate.url for candidate in media},
                                 {server.url(f"/video/article-{index}")
                                  for index in range(1, 5)},
                                 "the logo link hid a capped player page")
                self.assertEqual(len(probe_urls(calls)), 4)
                for index, candidate in enumerate(sorted(media, key=lambda c: c.url)):
                    job = YtdlpJob(
                        candidate.url,
                        JobOptions(dest=Path(tmp) / "downloads" / f"clip-{index}",
                                   ytdlp_path=str(binary)),
                        media=candidate.meta["media"])
                    result = job.run()
                    self.assertEqual(Path(result.path).read_bytes(),
                                     b"downloaded-video")

    def test_same_url_as_root_and_page_link_probes_metadata_once(self):
        pages = {
            "/article": ARTICLE_PAGE,
            "/news": b'<html><head><title>News</title></head><body>'
                     b'<a href="/article">story</a></body></html>',
        }
        info = {"title": "Root Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages=pages) as server:
                binary = make_media_binary(Path(tmp) / "yt-dlp", info, calls)
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
                article = server.url("/article")

                def match(url: str) -> str | None:
                    return "NewsIE" if url == article else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [article, server.url("/news")])
            self.assertEqual(probe_urls(calls).count(article), 1,
                             "the same URL launched two metadata processes")
            candidates = [candidate for candidate in self._candidates(events)
                          if candidate.url == article]
            self.assertEqual(len(candidates), 2)
            job = YtdlpJob(
                article,
                JobOptions(dest=Path(tmp) / "downloads" / "root-clip",
                           ytdlp_path=str(binary)),
                media=candidates[0].meta["media"])
            result = job.run()
            self.assertEqual(Path(result.path).read_bytes(), b"downloaded-video")

    def test_same_url_through_mining_and_root_probes_metadata_once(self):
        pages = {
            "/article": ARTICLE_PAGE,
            "/hub": b'<html><head><title>Hub</title></head><body>'
                    b'<a href="/article">story</a></body></html>',
        }
        info = {"title": "Mined Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        no_media = {"title": "Hub", "ext": "unknown_video",
                    "direct": True, "_type": "video"}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            script = f'''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(calls)!r}).open("a", encoding="utf-8") as handle:
    handle.write(args[-1] + chr(10))
if "/article" in args[-1]:
    print({json.dumps(info)!r})
else:
    print({json.dumps(no_media)!r})
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            with LocalServer(PAYLOAD, pages=pages) as server:
                article = server.url("/article")
                hub = server.url("/hub")
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if url in (article, hub) else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [article, hub])
            self.assertEqual(probe_urls(calls).count(article), 1,
                             "mining and the root launched two metadata processes")
            candidates = [candidate for candidate in self._candidates(events)
                          if candidate.url == article]
            self.assertEqual(len(candidates), 2)

    def test_duplicate_links_and_several_roots_share_one_metadata_process(self):
        pages = {
            "/article": ARTICLE_PAGE,
            "/one": b'<html><head><title>One</title></head><body>'
                    b'<a href="/article">a</a><a href="/article">again</a>'
                    b'</body></html>',
            "/two": b'<html><head><title>Two</title></head><body>'
                    b'<a href="/article">a</a></body></html>',
        }
        info = {"title": "Shared Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages=pages) as server:
                binary = make_media_binary(Path(tmp) / "yt-dlp", info, calls)
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
                article = server.url("/article")

                def match(url: str) -> str | None:
                    return "NewsIE" if url == article else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings,
                                       [server.url("/one"), server.url("/two")])
            self.assertEqual(probe_urls(calls).count(article), 1,
                             "duplicate/root links launched two metadata processes")
            candidates = [candidate for candidate in self._candidates(events)
                          if candidate.url == article]
            self.assertEqual(len(candidates), 2)
            job = YtdlpJob(
                article,
                JobOptions(dest=Path(tmp) / "downloads" / "shared-clip",
                           ytdlp_path=str(binary)),
                media=candidates[0].meta["media"])
            result = job.run()
            self.assertEqual(Path(result.path).read_bytes(), b"downloaded-video")

    def test_spent_extractor_probe_budget_never_authorizes_a_path_hint(self):
        pages = {"/page": FOUR_ARTICLES}
        for index in range(1, 5):
            pages[f"/video/article-{index}"] = EMPTY_ARTICLE
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages=pages) as server:
                binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                           error="ERROR: no media")
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if "/video/article-" in url else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            self.assertEqual(self._candidates(events), [],
                             "a path hint produced a job after the probe budget ran out")
            self.assertEqual(probe_calls(calls), 4,
                             "the bounded overflow check ran for the skipped page only")

    def test_fourth_extractor_page_still_downloads_via_bounded_overflow(self):
        pages = {"/page": FOUR_ARTICLES}
        for index in range(1, 5):
            pages[f"/video/article-{index}"] = EMPTY_ARTICLE
        info = {"title": "Fourth Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages=pages) as server:
                binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if "/video/article-" in url else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            candidates = self._candidates(events)
            self.assertEqual({candidate.url for candidate in candidates},
                             {server.url(f"/video/article-{index}")
                              for index in range(1, 5)},
                             "a real fourth page was lost after the probe budget")
            self.assertEqual(probe_calls(calls), 4)

    def test_capped_player_page_with_a_nav_link_still_downloads(self):
        pages = {"/page": FOUR_ARTICLES}
        for index in range(1, 5):
            pages[f"/video/article-{index}"] = NAV_ARTICLE
        info = {"title": "Nav Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        no_media = {"title": "Other", "ext": "unknown_video",
                    "direct": True, "_type": "video"}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            script = f'''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(calls)!r}).open("a", encoding="utf-8") as handle:
    handle.write(args[-1] + chr(10))
if "/video/article-" in args[-1]:
    print({json.dumps(info)!r})
else:
    print({json.dumps(no_media)!r})
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            with LocalServer(PAYLOAD, pages=pages) as server:
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                    ytdlp_probe=True)

                def match(url: str) -> str | None:
                    return "NewsIE" if "/video/article-" in url else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            self.assertEqual({candidate.url for candidate in self._candidates(events)},
                             {server.url(f"/video/article-{index}")
                              for index in range(1, 5)},
                             "a nav link hid a real capped player page")
            self.assertEqual(len(probe_urls(calls)), 6, probe_urls(calls))

    def test_extractor_validation_has_its_own_budget(self):
        info = {"title": "Nested Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        no_media = {"title": "Article", "ext": "unknown_video",
                    "direct": True, "_type": "video"}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            script = f'''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(calls)!r}).open("a", encoding="utf-8") as handle:
    handle.write(args[-1] + chr(10))
if "/watch/" in args[-1]:
    print({json.dumps(info)!r})
else:
    print({json.dumps(no_media)!r})
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            pages = {"/page": THREE_ARTICLES_AND_WATCH}
            for index in range(1, 4):
                pages[f"/article-{index}"] = EMPTY_ARTICLE
            with LocalServer(PAYLOAD, pages=pages) as server:
                watch = server.url("/watch/media")
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                    ytdlp_probe=True)

                def match(url: str) -> str | None:
                    return "NewsIE" if "/article-" in url else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            candidates = self._candidates(events)
            self.assertEqual([candidate.url for candidate in candidates], [watch],
                             "extractor checks consumed the opt-in probe budget")
            urls = probe_urls(calls)
            self.assertEqual(len(urls), 5, urls)
            self.assertIn(watch, urls)

    def test_ten_real_extractor_pages_all_download_under_the_cap(self):
        root_page = b"<html><head><title>Many</title></head><body>" + b"".join(
            f'<a href="/video/a{index}">{index}</a>'.encode()
            for index in range(1, 11)) + b"</body></html>"
        pages = {"/page": root_page}
        for index in range(1, 11):
            pages[f"/video/a{index}"] = EMPTY_ARTICLE
        info = {"title": "Many Clips", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages=pages) as server:
                binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if "/video/a" in url else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            candidates = [candidate for candidate in self._candidates(events)
                          if candidate.engine == "ytdlp"]
            self.assertEqual({candidate.url for candidate in candidates},
                             {server.url(f"/video/a{index}")
                              for index in range(1, 11)},
                             "the page-mining cap lost a real page")
            self.assertEqual(probe_calls(calls), 10)

    def test_forty_real_extractor_pages_all_download_under_the_cap(self):
        root_page = b"<html><head><title>Many</title></head><body>" + b"".join(
            f'<a href="/video/b{index}">{index}</a>'.encode()
            for index in range(1, 41)) + b"</body></html>"
        pages = {"/page": root_page}
        for index in range(1, 41):
            pages[f"/video/b{index}"] = EMPTY_ARTICLE
        info = {"title": "Many Clips", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages=pages) as server:
                binary = make_media_binary(Path(tmp) / "yt-dlp", info, calls)
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if "/video/b" in url else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
                media = [candidate for candidate in self._candidates(events)
                         if candidate.engine == "ytdlp"]
                self.assertEqual({candidate.url for candidate in media},
                                 {server.url(f"/video/b{index}")
                                  for index in range(1, 41)},
                                 "the page-mining cap lost a real page")
                self.assertEqual(len(probe_urls(calls)), 40)
                job = YtdlpJob(
                    media[0].url,
                    JobOptions(dest=Path(tmp) / "downloads" / "many-clip",
                               ytdlp_path=str(binary)),
                    media=media[0].meta["media"])
                result = job.run()
                self.assertEqual(Path(result.path).read_bytes(), b"downloaded-video")

    def test_page_beyond_crawl_cap_gets_one_metadata_only_check(self):
        root_page = b"<html><head><title>Overflow</title></head><body>" + b"".join(
            f'<a href="/video/c{index}">{index}</a>'.encode()
            for index in range(1, 69)) + b"</body></html>"
        pages = {"/page": root_page}
        for index in range(1, 69):
            pages[f"/video/c{index}"] = EMPTY_ARTICLE
        info = {"title": "Overflow Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            with LocalServer(PAYLOAD, pages=pages) as server:
                binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if "/video/c" in url else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            candidates = [candidate for candidate in self._candidates(events)
                          if candidate.engine == "ytdlp"]
            self.assertEqual(len(candidates), 68)
            self.assertEqual(probe_calls(calls), 68)

    def test_extractor_playlist_root_keeps_behavior_when_expansion_is_off(self):
        info = {"_type": "playlist", "title": "List", "entries": [
            {"url": "https://niche.invalid/one", "title": "One", "ext": "mp4"},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                expand_playlists=False)
            with patch("jdlite.extractor.extractor_for", return_value="NicheIE"):
                events = self._run(settings, ["https://niche.invalid/list/1"])
            candidates = self._candidates(events)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0].engine, "ytdlp")
            self.assertEqual(candidates[0].name, "List.mp4")
            self.assertEqual(probe_calls(calls), 1)

    def test_nested_extractor_page_gets_a_bounded_overflow_check(self):
        root_page = (b"<html><head><title>Nested</title></head><body>"
                     b'<a href="/article-1">1</a>'
                     b'<a href="/article-2">2</a>'
                     b'<a href="/article-3">3</a>'
                     b'<a href="/hub">hub</a></body></html>')
        hub_page = b'<html><head><title>Hub</title></head><body>' \
                   b'<a href="/nested">nested</a></body></html>'
        info = {"title": "Nested Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        no_media = {"title": "Article", "ext": "unknown_video",
                    "direct": True, "_type": "video"}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            script = f'''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(calls)!r}).open("a", encoding="utf-8") as handle:
    handle.write(args[-1] + chr(10))
if "/nested" in args[-1]:
    print({json.dumps(info)!r})
else:
    print({json.dumps(no_media)!r})
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            pages = {"/page": root_page, "/hub": hub_page,
                     "/nested": EMPTY_ARTICLE}
            for index in range(1, 4):
                pages[f"/article-{index}"] = EMPTY_ARTICLE
            with LocalServer(PAYLOAD, pages=pages) as server:
                nested = server.url("/nested")
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary))

                def match(url: str) -> str | None:
                    return "NewsIE" if "/article-" in url or url.endswith(
                        ("/hub", "/nested")) else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            candidates = self._candidates(events)
            self.assertEqual([candidate.url for candidate in candidates], [nested])
            self.assertEqual(candidates[0].engine, "ytdlp")

    def test_mined_extractor_page_still_uses_the_opt_in_page_probe(self):
        info = {"title": "Nested Clip", "ext": "mp4",
                "formats": [{"ext": "mp4"}]}
        no_media = {"title": "Article", "ext": "unknown_video",
                    "direct": True, "_type": "video"}
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            script = f'''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(calls)!r}).open("a", encoding="utf-8") as handle:
    handle.write(args[-1] + chr(10))
if "/watch/" in args[-1]:
    print({json.dumps(info)!r})
else:
    print({json.dumps(no_media)!r})
'''
            binary = make_executable(Path(tmp) / "yt-dlp", script)
            with LocalServer(PAYLOAD, pages={"/page": NEWS_PAGE,
                                             "/article": WATCH_ARTICLE}) as server:
                target = server.url("/article")
                watch = server.url("/watch/media")
                settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                    ytdlp_probe=True)

                def match(url: str) -> str | None:
                    return "NewsIE" if url == target else None

                with patch("jdlite.extractor.extractor_for", side_effect=match):
                    events = self._run(settings, [server.url("/page")])
            candidates = self._candidates(events)
            self.assertEqual([candidate.engine for candidate in candidates],
                             ["ytdlp"], calls.read_text())
            self.assertEqual(candidates[0].url, watch)
            self.assertEqual(candidates[0].name, "Nested Clip.mp4")
            urls = probe_urls(calls)
            self.assertEqual(len(urls), 3, urls)
            self.assertIn(watch, urls)

    def test_full_extractor_matching_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary = make_probe_binary(Path(tmp) / "yt-dlp", None, calls,
                                       error="ERROR: Unsupported URL")
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                use_ytdlp_extractors=False, probe_links=False)
            with patch("jdlite.extractor.extractor_for", return_value="NicheIE") as match:
                events = self._run(settings, ["https://niche.invalid/watch/1"])
            self.assertFalse(match.called)
            self.assertEqual(probe_calls(calls), 0)
            self.assertEqual([candidate.engine for candidate in self._candidates(events)],
                             ["http"])

    def test_direct_media_file_is_not_sent_to_an_extractor(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"title": "Direct", "ext": "mp4",
                    "formats": [{"ext": "mp4"}]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary),
                                probe_links=False)
            with patch("jdlite.extractor.extractor_for", return_value="NicheIE") as match:
                events = self._run(settings,
                                   ["https://niche.invalid/movie.mp4"])
            self.assertFalse(match.called)
            self.assertEqual(probe_calls(calls), 0)
            self.assertEqual([candidate.engine for candidate in self._candidates(events)],
                             ["http"])

    def test_matched_extractor_expands_a_playlist_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            info = {"_type": "playlist", "title": "Niche List", "entries": [
                {"url": "https://niche.invalid/one", "title": "One", "ext": "mp4"},
            ]}
            binary = make_probe_binary(Path(tmp) / "yt-dlp", info, calls)
            settings = Settings(download_dir=tmp, ytdlp_path=str(binary))
            with patch("jdlite.extractor.extractor_for", return_value="NicheIE"):
                events = self._run(settings, ["https://niche.invalid/playlist/1"])
            candidates = self._candidates(events)
            self.assertEqual([candidate.name for candidate in candidates], ["One.mp4"])
            self.assertTrue(all(candidate.engine == "ytdlp"
                                for candidate in candidates))
            self.assertTrue(any(kind == "package" and payload.get("name") == "Niche List"
                                for kind, payload in events))


class YtdlpJobTest(unittest.TestCase):
    def test_extensionless_destination_gets_the_media_extension(self):
        fake = make_executable(self.tmp / "yt-dlp", '''#!/usr/bin/env python3
import sys
args = sys.argv[1:]
output = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
with open(output, "wb") as handle:
    handle.write(b"template-media")
''')
        job = YtdlpJob("https://example.com/v/5",
                       self._options(fake, self.tmp / "watch"))
        result = job.run()
        self.assertEqual(Path(result.path), self.tmp / "watch.mp4")
        self.assertEqual(Path(result.path).read_bytes(), b"template-media")
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jdlite-ytdlp-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _options(self, executable: Path, dest: Path) -> JobOptions:
        return JobOptions(dest=dest, ytdlp_path=str(executable), timeout=30,
                          format_selector="bv*+ba/b")

    def test_progress_and_output(self):
        fake = make_executable(self.tmp / "yt-dlp", FAKE_YTDLP)
        dest = self.tmp / "Fake Song.m4a"
        events: list[tuple[str, dict]] = []
        job = YtdlpJob("https://example.com/v/1", self._options(fake, dest),
                       emit=lambda kind, **p: events.append((kind, p)),
                       media={"ext": "m4a"})
        result = job.run()
        self.assertTrue(Path(result.path).exists())
        self.assertEqual(Path(result.path).stat().st_size, len(b"fake-media" * 1024))
        progress = [p for kind, p in events if kind == "progress"]
        self.assertTrue(progress, "no progress events")
        self.assertEqual(progress[-1]["downloaded"], len(b"fake-media" * 1024))
        self.assertTrue(all("connections" not in p for p in progress),
                        "progress must not carry the connection count")
        connections = [p.get("connections") for kind, p in events
                       if kind == "connections"]
        self.assertEqual(connections, [1, 0],
                         "yt-dlp must report one connection and clear it after")

    def test_remux_clears_connection_count_before_exit(self):
        release = self.tmp / "release-remux"
        finished = self.tmp / "finished-remux"
        script = f'''#!/usr/bin/env python3
import os, sys, time
args = sys.argv[1:]
output = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
data = b"remuxed-media" * 64
print("@@JDLITE@@1024|%d|1024.0|1" % len(data), flush=True)
print("[VideoRemuxer] Remuxing video from webm to mp4", flush=True)
deadline = time.time() + 2
while not os.path.exists({str(release)!r}) and time.time() < deadline:
    time.sleep(0.01)
open({str(finished)!r}, "wb").write(b"done")
with open(output, "wb") as handle:
    handle.write(data)
'''
        fake = make_executable(self.tmp / "yt-dlp", script)
        events: list[tuple[str, dict]] = []
        zero_before_exit: list[bool] = []

        def emit(kind, **payload):
            events.append((kind, payload))
            if kind == "connections" and payload.get("connections") == 0:
                zero_before_exit.append(not finished.exists())
                release.write_text("go", encoding="utf-8")

        dest = self.tmp / "Remux.mp4"
        job = YtdlpJob("https://example.com/v/remux",
                       self._options(fake, dest), emit=emit,
                       media={"ext": "mp4"})
        result = job.run()
        self.assertEqual(Path(result.path), dest)
        self.assertEqual(dest.read_bytes(), b"remuxed-media" * 64)
        progress = [payload for kind, payload in events if kind == "progress"]
        self.assertTrue(progress)
        self.assertTrue(all("connections" not in payload for payload in progress))
        counts = [payload.get("connections") for kind, payload in events
                  if kind == "connections"]
        self.assertEqual(counts, [1, 0])
        self.assertEqual(zero_before_exit, [True],
                         "remux must clear the count before yt-dlp exits")

    def test_classic_progress_emits_explicit_connection_count(self):
        dest = self.tmp / "Classic.mp4"
        script = f'''#!/usr/bin/env python3
import sys
args = sys.argv[1:]
output = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
print("[download]  50.0% of 2.00KiB at 1.00KiB/s ETA 00:01", flush=True)
with open(output, "wb") as handle:
    handle.write({b"classic-media"!r})
'''
        fake = make_executable(self.tmp / "yt-dlp", script)
        events: list[tuple[str, dict]] = []
        job = YtdlpJob("https://example.com/v/classic",
                       self._options(fake, dest),
                       emit=lambda kind, **p: events.append((kind, p)),
                       media={"ext": "mp4"})
        result = job.run()
        self.assertEqual(Path(result.path), dest)
        progress = [payload for kind, payload in events if kind == "progress"]
        self.assertEqual(len(progress), 1)
        self.assertEqual(progress[0]["downloaded"], 1024)
        self.assertEqual(progress[0]["size"], 2048)
        self.assertEqual(progress[0]["speed"], 1024.0)
        self.assertTrue(all("connections" not in payload for payload in progress))
        counts = [payload.get("connections") for kind, payload in events
                  if kind == "connections"]
        self.assertEqual(counts, [1, 0])

    def test_existing_destination_is_not_reused(self):
        fake = make_executable(self.tmp / "yt-dlp", FAKE_YTDLP)
        data = b"fake-media" * 1024
        dest = self.tmp / "Stale Song.m4a"
        stale = b"X" * len(data)
        dest.write_bytes(stale)
        job = YtdlpJob("https://example.com/v/3", self._options(fake, dest),
                       media={"ext": "m4a"})
        result = job.run()
        new_path = Path(result.path)
        self.assertNotEqual(new_path, dest,
                            "yt-dlp must not return the pre-existing file")
        self.assertEqual(new_path.read_bytes(), data)
        self.assertEqual(dest.read_bytes(), stale)
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir() if p.suffix == ".m4a"),
            ["Stale Song (1).m4a", "Stale Song.m4a"],
        )

    def test_identical_existing_destination_is_deduplicated(self):
        fake = make_executable(self.tmp / "yt-dlp", FAKE_YTDLP)
        data = b"fake-media" * 1024
        dest = self.tmp / "Same Song.m4a"
        dest.write_bytes(data)
        job = YtdlpJob("https://example.com/v/4", self._options(fake, dest),
                       media={"ext": "m4a"})
        result = job.run()
        self.assertEqual(Path(result.path), dest)
        self.assertEqual(dest.read_bytes(), data)
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir() if p.suffix == ".m4a"),
            ["Same Song.m4a"],
        )

    def test_existing_extensionless_output_is_not_reused(self):
        stale = self.tmp / "watch.mp4"
        stale.write_bytes(b"stale-media")
        fake = make_executable(self.tmp / "yt-dlp", '''#!/usr/bin/env python3
import sys
args = sys.argv[1:]
output = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
with open(output, "wb") as handle:
    handle.write(b"fresh-media")
''')
        job = YtdlpJob("https://example.com/v/6",
                       self._options(fake, self.tmp / "watch"))
        result = job.run()
        self.assertEqual(Path(result.path), self.tmp / "watch (1).mp4")
        self.assertEqual(Path(result.path).read_bytes(), b"fresh-media")
        self.assertEqual(stale.read_bytes(), b"stale-media",
                         "a new download reused the old file's name")

    def test_stale_sibling_is_not_adopted_without_new_output(self):
        stale = self.tmp / "watch.mp4"
        stale.write_bytes(b"stale-media")
        fake = make_executable(self.tmp / "yt-dlp", "#!/usr/bin/env python3\n")
        job = YtdlpJob("https://example.com/v/7",
                       self._options(fake, self.tmp / "watch.mkv"))
        with self.assertRaises(JobError) as context:
            job.run()
        self.assertIn("produced no file", str(context.exception))
        self.assertEqual(stale.read_bytes(), b"stale-media")

    def test_error_message(self):
        fake = make_executable(self.tmp / "yt-dlp", FAIL_YTDLP)
        job = YtdlpJob("https://example.com/v/2", self._options(fake, self.tmp / "x.mp4"))
        with self.assertRaises(JobError) as context:
            job.run()
        self.assertIn("video unavailable", str(context.exception))

    def test_metadata_helpers(self):
        info = {
            "title": "Clip",
            "requested_formats": [
                {"vcodec": "vp9", "acodec": "none", "ext": "webm",
                 "filesize": 1000},
                {"vcodec": "none", "acodec": "opus", "ext": "webm",
                 "filesize": 500},
            ],
        }
        described = describe_media(info)
        self.assertEqual(described["name"], "Clip.mp4")
        self.assertEqual(described["size"], 1500)
        entries = playlist_entries({
            "entries": [
                {"url": "https://example.com/a", "title": "A"},
                {"id": "abc", "extractor_key": "Youtube", "title": "B"},
                {"url": "https://example.com/c", "title": "C", "ext": "webm"},
                {"title": "no url"},
            ]
        })
        self.assertEqual(len(entries), 3)
        self.assertTrue(entries[0]["url"].endswith("/a"))
        self.assertIn("watch?v=abc", entries[1]["url"])
        # No guessed extension for entries that do not advertise one.
        self.assertEqual(entries[0]["name"], "A")
        self.assertEqual(entries[2]["name"], "C.mp4")

    def test_ytdlp_command_redaction(self):
        command = ["yt-dlp", "--username", "u", "--password", "s3cret",
                   "--video-password=pw", "--proxy", "http://user:proxysecret@proxy:8080",
                   "https://example.com"]
        redacted = redacted_command(command)
        self.assertNotIn("s3cret", redacted)
        self.assertNotIn("--video-password=pw", redacted)
        self.assertNotIn("proxysecret", " ".join(redacted))
        self.assertIn("***", redacted)
        self.assertIn("--video-password=***", redacted)
        self.assertIn("http://***@proxy:8080", redacted)
        self.assertIn("https://example.com", redacted)


@unittest.skipUnless(
    shutil.which("yt-dlp") and shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "real yt-dlp, ffmpeg and ffprobe are required")
class EndToEndDownloadTest(unittest.TestCase):
    """Scrape -> queue -> engine -> playable file, with real local media.

    These use the application's own Analyzer, DownloadManager and jobs. The
    media is small real H.264/AAC produced by ffmpeg, and the local server
    refuses the media unless the page referer and the page's session cookie
    arrive with the job's requests.
    """

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="jdlite-e2e-"))
        cls.direct = cls.root / "direct.mp4"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(cls.direct),
        ], check=True, timeout=60)
        cls.dash = cls.root / "dash"
        cls.dash.mkdir()
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-g", "10", "-keyint_min", "10",
            "-sc_threshold", "0", "-c:a", "aac", "-b:a", "64k",
            "-f", "dash", "-seg_duration", "1", "-use_template", "1",
            "-use_timeline", "1", str(cls.dash / "manifest.mpd"),
        ], check=True, timeout=60)
        cls.hls = cls.root / "hls"
        cls.hls.mkdir()
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10",
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-g", "10", "-keyint_min", "10", "-sc_threshold", "0", "-f", "hls",
            "-hls_time", "1", "-hls_list_size", "0",
            "-hls_segment_filename", str(cls.hls / "video%03d.ts"),
            str(cls.hls / "video.m3u8"),
        ], check=True, timeout=60)
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-vn",
            "-c:a", "aac", "-b:a", "64k", "-f", "hls", "-hls_time", "1",
            "-hls_list_size", "0", "-hls_segment_filename",
            str(cls.hls / "audio%03d.ts"), str(cls.hls / "audio.m3u8"),
        ], check=True, timeout=60)
        (cls.hls / "master.m3u8").write_text(
            "#EXTM3U\n#EXT-X-VERSION:3\n"
            "#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"aud\",NAME=\"English\","
            "DEFAULT=YES,AUTOSELECT=YES,URI=\"audio.m3u8\"\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=160x120,"
            "AUDIO=\"aud\",CODECS=\"avc1.42c00a,mp4a.40.2\"\n"
            "video.m3u8\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    @staticmethod
    def _playable(path: Path) -> set[str]:
        completed = subprocess.run([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", str(path),
        ], capture_output=True, text=True, timeout=30)
        if completed.returncode != 0:
            return set()
        return {line.strip() for line in completed.stdout.splitlines() if line.strip()}

    def _download(self, tmp: str, server: LocalServer, page: str,
                  *, expected_engine: str, expect_referer: str,
                  media_root: bool = False):
        events: list[tuple[str, dict]] = []
        analyzer = Analyzer(
            Settings(download_dir=tmp), AccountStore(Path(tmp) / "accounts.json"),
            lambda kind, **payload: events.append((kind, payload)))
        root = server.url(page)
        if media_root:
            # Exercise the broad media-domain root path without relying on a
            # third-party host being reachable or non-DRM.
            with patch("jdlite.extractor.is_media_site",
                       side_effect=lambda url: url == root), \
                    patch("jdlite.extractor.media_metadata",
                          side_effect=JobError("yt-dlp: ERROR: login required")):
                analyzer.run([root])
        else:
            analyzer.run([root])
        candidates = [payload["candidate"] for kind, payload in events if kind == "link"]
        self.assertEqual(len(candidates), 1, candidates)
        candidate = candidates[0]
        self.assertEqual(candidate.engine, expected_engine)
        self.assertEqual(candidate.referer, expect_referer)
        self.assertEqual(
            [(item["name"], item["value"], item["domain"])
             for item in candidate.meta["cookies"]],
            [("session", "abc", "127.0.0.1")])

        manager = DownloadManager(
            Settings(download_dir=tmp), AccountStore(Path(tmp) / "accounts.json"),
            StatsTracker())
        try:
            _package, added, uids = manager.add_from_grab("E2E", [{
                "url": candidate.url, "name": candidate.name,
                "size": candidate.size, "host": candidate.host,
                "engine": candidate.engine, "comment": candidate.comment,
                "referer": candidate.referer, "meta": candidate.meta,
            }])
            self.assertEqual(added, 1)
            manager.start_links(uids)
            deadline = time.monotonic() + 60
            found = None
            while time.monotonic() < deadline:
                manager.tick()
                found = manager.lookup(uids[0])
                if found and found[1].state in (State.FINISHED, State.FAILED,
                                                State.OFFLINE):
                    break
                time.sleep(0.05)
            manager.tick()
            self.assertIsNotNone(found)
            link = found[1]
            self.assertEqual(link.state, State.FINISHED, link.error)
            path = Path(link.path)
            self.assertTrue(path.exists(), link.path)
            self.assertGreater(path.stat().st_size, 1000)
            return path
        finally:
            manager.shutdown()

    def test_nested_iframe_media_downloads_with_referer_and_cookie(self):
        outer = (b'<html><head><title>Embed</title></head><body>'
                 b'<iframe src="/player"></iframe></body></html>')
        player = (b'<html><head><title>Player</title></head><body>'
                  b'<iframe src="/nested-player"></iframe></body></html>')
        nested = (b'<html><head><title>Nested player</title></head><body>'
                  b'<iframe src="/deep-player"></iframe></body></html>')
        deep = (b'<html><head><title>Deep player</title></head><body>'
                b'<video src="/media/clip.mp4"></video></body></html>')
        payloads = {"/media/clip.mp4": self.direct.read_bytes()}
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                b"", payloads=payloads,
                pages={"/outer": outer, "/player": player,
                       "/nested-player": nested, "/deep-player": deep},
                require_referer="/media/", require_cookie="/media/",
                set_cookie="session=abc; Path=/") as server:
            deep_url = server.url("/deep-player")
            path = self._download(tmp, server, "/outer", expected_engine="http",
                                  expect_referer=deep_url)
            self.assertEqual(self._playable(path), {"video", "audio"})
            self.assertEqual(server.handler.gate_failures, 0)
            self.assertEqual(server.handler.seen_referer, deep_url)
            self.assertIn("session=abc", server.handler.seen_cookie)
            self.assertGreater(server.served(), 0)

    def test_media_domain_fallback_downloads_with_page_headers(self):
        page = (b'<html><head><title>Media root</title></head><body>'
                b'<video src="/media/clip.mp4"></video></body></html>')
        payloads = {"/media/clip.mp4": self.direct.read_bytes()}
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                b"", payloads=payloads, pages={"/article": page},
                require_referer="/media/", require_cookie="/media/",
                set_cookie="session=abc; Path=/") as server:
            page_url = server.url("/article")
            path = self._download(tmp, server, "/article", expected_engine="http",
                                  expect_referer=page_url, media_root=True)
            self.assertEqual(self._playable(path), {"video", "audio"})
            self.assertEqual(server.handler.gate_failures, 0)
            self.assertEqual(server.handler.seen_referer, page_url)
            self.assertIn("session=abc", server.handler.seen_cookie)
            self.assertGreater(server.served(), 0)

    def test_hls_manifest_downloads_and_merges_audio_video(self):
        page = (b'<html><head><title>HLS page</title></head><body>'
                b'<video src="/hls/master.m3u8"></video></body></html>')
        payloads = {f"/hls/{item.name}": item.read_bytes()
                    for item in self.hls.iterdir() if item.is_file()}
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                b"", payloads=payloads, pages={"/hlspage": page},
                require_referer="/hls/", require_cookie="/hls/",
                set_cookie="session=abc; Path=/") as server:
            page_url = server.url("/hlspage")
            path = self._download(tmp, server, "/hlspage", expected_engine="ytdlp",
                                  expect_referer=page_url)
            self.assertEqual(path.suffix.lower(), ".mp4")
            self.assertEqual(self._playable(path), {"video", "audio"})
            self.assertEqual(server.handler.gate_failures, 0)
            self.assertEqual(server.handler.seen_referer, page_url)
            self.assertIn("session=abc", server.handler.seen_cookie)
            self.assertGreater(server.served(), 0)

    def test_dash_manifest_downloads_and_merges_audio_video(self):
        page = (b'<html><head><title>DASH page</title></head><body>'
                b'<video src="/dash/manifest.mpd"></video></body></html>')
        payloads = {f"/dash/{item.name}": item.read_bytes()
                    for item in self.dash.iterdir() if item.is_file()}
        with tempfile.TemporaryDirectory() as tmp, LocalServer(
                b"", payloads=payloads, pages={"/dashpage": page},
                require_referer="/dash/", require_cookie="/dash/",
                set_cookie="session=abc; Path=/") as server:
            page_url = server.url("/dashpage")
            path = self._download(tmp, server, "/dashpage", expected_engine="ytdlp",
                                  expect_referer=page_url)
            self.assertEqual(path.suffix.lower(), ".mp4")
            self.assertEqual(self._playable(path), {"video", "audio"})
            self.assertEqual(server.handler.gate_failures, 0)
            self.assertEqual(server.handler.seen_referer, page_url)
            self.assertIn("session=abc", server.handler.seen_cookie)
            self.assertGreater(server.served(), 0)


class ArchiveTest(unittest.TestCase):
    def test_zip_extraction(self):
        if not (shutil.which("unzip") or shutil.which("7z") or shutil.which("7zz")):
            self.skipTest("no zip extractor installed")
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "payload.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.write(__file__, "test_note.py")
                handle.writestr("nested/readme.txt", "hello")
            ok, message = extract_archive(archive)
            self.assertTrue(ok, message)
            target = Path(tmp) / "payload"
            self.assertTrue((target / "test_note.py").exists())
            self.assertEqual((target / "nested" / "readme.txt").read_text(), "hello")

    def test_missing_tools_list(self):
        names = missing_tool_packages()
        self.assertIsInstance(names, list)
        for name in names:
            self.assertIn(name, ("unzip", "unrar", "7zip"))


class SpeedLimitTest(unittest.TestCase):
    def test_engine_respects_limit(self):
        from jdlite.engine_http import HttpJob
        from jdlite.net import RateLimiter

        with tempfile.TemporaryDirectory() as tmp, LocalServer(PAYLOAD) as server:
            dest = Path(tmp) / "limited.bin"
            limiter = RateLimiter(1024 * 1024)
            job = HttpJob(server.url("/file.bin"),
                          JobOptions(dest=dest, chunks=1, retries=0, timeout=10), limiter=limiter)
            started = time.monotonic()
            job.run()
            elapsed = time.monotonic() - started
            self.assertTrue(dest.exists())
            # 256 KiB at 1 MiB/s is at least a quarter second.
            self.assertGreater(elapsed, 0.12)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
