"""Quality picks and single-container assembly for yt-dlp links."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="jdlite-quality-tests-"))
os.environ.setdefault("XDG_CONFIG_HOME", str(TMP / "config"))
os.environ.setdefault("XDG_CACHE_HOME", str(TMP / "cache"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from jdlite.accounts import AccountStore  # noqa: E402
from jdlite.config import Settings  # noqa: E402
from jdlite.engine_ytdlp import (  # noqa: E402
    YtdlpJob,
    describe_media,
    quality_formats,
    quality_selector,
)
from jdlite.engines import JobError, JobOptions  # noqa: E402
from jdlite.grabber import GrabLink, GrabPackage, LinkGrabber  # noqa: E402
from jdlite.manager import DownloadManager  # noqa: E402
from jdlite.models import State  # noqa: E402
from jdlite.stats import StatsTracker  # noqa: E402
from jdlite.ui.downloadview import COL_COMMENT, DownloadTree  # noqa: E402
from jdlite.ui.quality_dialog import QualityDialog  # noqa: E402

QUALITY_FORMATS = [
    {"id": "137", "height": 1080, "fps": 30, "ext": "mp4",
     "vcodec": "avc1", "acodec": "", "size": 1_000_000, "tbr": 4500,
     "audio_only": False, "hdr": "", "note": ""},
    {"id": "140", "ext": "m4a", "vcodec": "", "acodec": "mp4a.40.2",
     "size": 100_000, "tbr": 128, "audio_only": True, "abr": 128},
]
COLORS = {"text": "#fff", "dim": "#888", "positive": "#3f3",
          "negative": "#f33", "warning": "#fa3", "accent": "#3af"}

VIDEO_INFO = {
    "title": "Clip",
    "formats": [
        {"format_id": "sb0", "vcodec": "none", "acodec": "none",
         "protocol": "mhtml"},
        {"format_id": "137", "height": 1080, "width": 1920, "fps": 30,
         "ext": "mp4", "vcodec": "avc1.640028", "acodec": "none",
         "filesize": 10_000_000, "tbr": 4500},
        {"format_id": "248", "height": 1080, "width": 1920, "fps": 30,
         "ext": "webm", "vcodec": "vp9", "acodec": "none",
         "filesize": 8_000_000},
        {"format_id": "140", "ext": "m4a", "vcodec": "none",
         "acodec": "mp4a.40.2", "abr": 128, "filesize": 2_000_000},
        {"format_id": "251", "ext": "webm", "vcodec": "none",
         "acodec": "opus", "abr": 160},
        {"format_id": "18", "height": 360, "ext": "mp4", "vcodec": "avc1",
         "acodec": "mp4a", "filesize": 1_000_000},
    ],
}


class QualityFormatTest(unittest.TestCase):
    def test_storyboards_are_not_qualities(self):
        rows = quality_formats(VIDEO_INFO)
        self.assertNotIn("sb0", [row["id"] for row in rows])
        self.assertEqual(len(rows), 5)

    def test_audio_and_video_rows_are_marked(self):
        rows = {row["id"]: row for row in quality_formats(VIDEO_INFO)}
        self.assertTrue(rows["140"]["audio_only"])
        self.assertFalse(rows["137"]["audio_only"])
        self.assertEqual(rows["137"]["height"], 1080)
        self.assertEqual(rows["140"]["acodec"], "mp4a.40.2")

    def test_description_carries_the_quality_list(self):
        described = describe_media(VIDEO_INFO)
        self.assertEqual(described["name"], "Clip.mp4")
        self.assertEqual(len(described["formats"]), 5)


class SelectorTest(unittest.TestCase):
    def test_best_available_keeps_the_ytdlp_default(self):
        self.assertEqual(quality_selector("", "best-m4a"), "bv*+ba/b")

    def test_video_is_paired_with_the_requested_audio(self):
        self.assertEqual(quality_selector("137", "best-m4a"),
                         "137+ba[ext=m4a]/ba/137")
        self.assertEqual(quality_selector("137", "251"), "137+251/137")
        self.assertEqual(quality_selector("248", "best"), "248+ba/248")

    def test_muxed_video_is_used_alone(self):
        self.assertEqual(quality_selector("18", "muxed"), "18")


class AssemblyJobTest(unittest.TestCase):
    """The chosen pick must merge into the requested container."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="jdlite-ytdlp-assembly-"))
        self.args_file = self.tmp / "args.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _job(self, dest: Path, **options) -> YtdlpJob:
        script = self.tmp / "yt-dlp"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            f"open({str(self.args_file)!r}, 'w').write(json.dumps(args))\n"
            "output = args[args.index('-o') + 1].replace('%(ext)s', 'mp4')\n"
            "open(output, 'wb').write(b'assembled')\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return YtdlpJob("https://example.com/v/1",
                        JobOptions(dest=dest, ytdlp_path=str(script), timeout=30,
                                   **options))

    def test_selected_pair_is_merged_into_one_mp4(self):
        job = self._job(self.tmp / "Clip.mp4",
                        format_selector="137+ba[ext=m4a]/ba/137",
                        container="mp4")
        result = job.run()
        self.assertEqual(Path(result.path), self.tmp / "Clip.mp4")
        self.assertEqual(Path(result.path).read_bytes(), b"assembled")
        args = json.loads(self.args_file.read_text(encoding="utf-8"))
        self.assertEqual(args[args.index("-f") + 1], "137+ba[ext=m4a]/ba/137")
        self.assertEqual(args[args.index("--merge-output-format") + 1], "mp4")
        self.assertEqual(args[args.index("--remux-video") + 1], "mp4")

    def test_analysis_format_does_not_override_the_pick(self):
        job = self._job(self.tmp / "Clip.mp4",
                        format_selector="248+251/248", container="mp4")
        job.media = {"format_id": "18", "ext": "mp4"}
        job.run()
        args = json.loads(self.args_file.read_text(encoding="utf-8"))
        self.assertEqual(args[args.index("-f") + 1], "248+251/248")

    def test_video_defaults_to_mp4_without_a_pick(self):
        job = self._job(self.tmp / "Clip.mkv")
        job.media = {"ext": "mkv", "formats": QUALITY_FORMATS}
        result = job.run()
        self.assertEqual(Path(result.path), self.tmp / "Clip.mkv")
        args = json.loads(self.args_file.read_text(encoding="utf-8"))
        self.assertEqual(args[args.index("--merge-output-format") + 1], "mp4")
        self.assertEqual(args[args.index("--remux-video") + 1], "mp4")

    def test_auto_container_keeps_the_source_container(self):
        job = self._job(self.tmp / "Clip.webm", container="auto")
        job.media = {"ext": "webm", "formats": QUALITY_FORMATS}
        job.run()
        args = json.loads(self.args_file.read_text(encoding="utf-8"))
        self.assertEqual(args[args.index("--merge-output-format") + 1], "webm")
        self.assertNotIn("--remux-video", args)

    def test_audio_only_download_keeps_its_format(self):
        job = self._job(self.tmp / "Song.m4a")
        job.media = {"ext": "m4a", "formats": [
            {"id": "140", "audio_only": True, "ext": "m4a"}]}
        result = job.run()
        self.assertEqual(Path(result.path), self.tmp / "Song.m4a")
        args = json.loads(self.args_file.read_text(encoding="utf-8"))
        self.assertNotIn("--merge-output-format", args)
        self.assertNotIn("--remux-video", args)

    def test_mp4_codec_failure_falls_back_to_mkv(self):
        script = self.tmp / "yt-dlp"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            f"open({str(self.args_file)!r}, 'a').write(json.dumps(args) + '\\n')\n"
            "container = (args[args.index('--merge-output-format') + 1]\n"
            "             if '--merge-output-format' in args else '')\n"
            "output = args[args.index('-o') + 1].replace('%(ext)s', container or 'mp4')\n"
            "if container == 'mp4':\n"
            "    open(output, 'wb').write(b'broken-merge')\n"
            "    print('ERROR: Postprocessing: Could not find tag for codec vorbis '\n"
            "          'in stream #1, codec not currently supported in container',\n"
            "          flush=True)\n"
            "    sys.exit(1)\n"
            "open(output, 'wb').write(b'fallback-media')\n",
            encoding="utf-8")
        script.chmod(0o755)
        job = YtdlpJob("https://example.com/v/1",
                       JobOptions(dest=self.tmp / "Clip.mp4",
                                  ytdlp_path=str(script), timeout=30),
                       media={"ext": "mp4", "formats": QUALITY_FORMATS})
        result = job.run()
        self.assertEqual(Path(result.path), self.tmp / "Clip.mkv")
        self.assertEqual(Path(result.path).read_bytes(), b"fallback-media")
        self.assertFalse((self.tmp / "Clip.mp4").exists(),
                         "the broken MP4 merge was kept")
        attempts = [json.loads(line) for line in
                    self.args_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(attempts), 2)
        first, second = attempts
        self.assertEqual(first[first.index("--merge-output-format") + 1], "mp4")
        self.assertEqual(second[second.index("--merge-output-format") + 1], "mkv")
        self.assertEqual(second[second.index("--remux-video") + 1], "mkv")

    def test_other_failures_are_not_retried_in_mkv(self):
        script = self.tmp / "yt-dlp"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            f"open({str(self.args_file)!r}, 'a').write(json.dumps(args) + '\\n')\n"
            "print('ERROR: video unavailable', flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8")
        script.chmod(0o755)
        job = YtdlpJob("https://example.com/v/1",
                       JobOptions(dest=self.tmp / "Clip.mp4",
                                  ytdlp_path=str(script), timeout=30),
                       media={"ext": "mp4", "formats": QUALITY_FORMATS})
        with self.assertRaises(JobError):
            job.run()
        attempts = self.args_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(attempts), 1)

    def test_container_error_detection(self):
        self.assertTrue(YtdlpJob._container_error(
            "Postprocessing: Could not find tag for codec vorbis in stream #1, "
            "codec not currently supported in container"))
        self.assertFalse(YtdlpJob._container_error("video unavailable"))


class GrabberQualityTest(unittest.TestCase):
    def setUp(self) -> None:
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self.tmp = Path(tempfile.mkdtemp(prefix="jdlite-grab-quality-"))
        self.grabber = LinkGrabber(Settings(download_dir=str(self.tmp)),
                                   AccountStore())

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _link(self, name: str = "Clip.webm") -> GrabLink:
        package = GrabPackage(key="https://example.com/v/1", name="Clip")
        link = GrabLink(url="https://example.com/v/1", name=name,
                        engine="ytdlp")
        package.links.append(link)
        self.grabber.packages.append(package)
        return link

    def test_choice_is_kept_with_the_link(self):
        link = self._link()
        choice = {"format": "137+ba[ext=m4a]/ba/137", "container": "mp4",
                  "label": "1080p · mp4", "video_id": "137",
                  "audio": "best-m4a"}
        self.assertTrue(self.grabber.set_quality(link.uid, choice))
        stored = link.meta["quality"]
        self.assertEqual(stored["format"], choice["format"])
        self.assertEqual(stored["container"], choice["container"])
        self.assertEqual(stored["label"], choice["label"])
        self.assertEqual(link.name, "Clip.mp4",
                         "the visible name should follow the MP4 container")

    def test_choice_can_be_cleared(self):
        link = self._link()
        self.grabber.set_quality(link.uid, {"format": "137", "container": "mp4"})
        self.assertTrue(self.grabber.set_quality(link.uid, None))
        self.assertNotIn("quality", link.meta)
        self.assertEqual(link.name, "Clip.webm")


class QualityDialogChoiceTest(unittest.TestCase):
    """The dialog's source option must not become an ``.auto`` file name."""

    def setUp(self) -> None:
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self.tmp = Path(tempfile.mkdtemp(prefix="jdlite-quality-dialog-"))
        self.grabber = LinkGrabber(Settings(download_dir=str(self.tmp)),
                                   AccountStore())
        self.link = self._link()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _link(self) -> GrabLink:
        package = GrabPackage(key="https://example.com/v/1", name="Clip")
        link = GrabLink(url="https://example.com/v/1", name="Clip.webm",
                        engine="ytdlp")
        package.links.append(link)
        self.grabber.packages.append(package)
        return link

    def _choose(self, container: str) -> dict:
        dialog = QualityDialog("Clip", quality_formats(VIDEO_INFO),
                               current={"video_id": "137"})
        index = dialog.container_box.findData(container)
        self.assertGreaterEqual(index, 0)
        dialog.container_box.setCurrentIndex(index)
        return dialog.choice()

    def test_source_container_keeps_the_source_name(self):
        choice = self._choose("auto")
        self.assertEqual(choice["container"], "auto")
        self.assertEqual(choice["ext"], "")
        self.assertTrue(self.grabber.set_quality(self.link.uid, choice))
        self.assertEqual(self.link.name, "Clip.webm")
        self.assertNotIn(".auto", self.link.name)

    def test_switching_containers_updates_and_restores_the_name(self):
        for container, expected in (("mp4", "Clip.mp4"),
                                    ("auto", "Clip.webm"),
                                    ("mp4", "Clip.mp4"),
                                    ("auto", "Clip.webm")):
            choice = self._choose(container)
            self.assertTrue(self.grabber.set_quality(self.link.uid, choice),
                            container)
            self.assertEqual(self.link.name, expected)
        self.assertTrue(self.grabber.set_quality(self.link.uid, None))
        self.assertEqual(self.link.name, "Clip.webm")

    def test_legacy_auto_name_recovers_its_source_name(self):
        self.link.name = "Clip.auto"
        self.link.meta["quality"] = {
            "format": "137+ba[ext=m4a]/ba/137", "container": "auto",
            "ext": "", "label": "1080p · source", "was": "Clip.webm",
            "video_id": "137", "audio": "best-m4a"}
        choice = self._choose("mp4")
        self.assertTrue(self.grabber.set_quality(self.link.uid, choice))
        self.assertEqual(self.link.name, "Clip.mp4")
        self.assertTrue(self.grabber.set_quality(self.link.uid, None))
        self.assertEqual(self.link.name, "Clip.webm")

    def test_user_rename_survives_source_and_clear(self):
        choice = self._choose("mp4")
        self.assertTrue(self.grabber.set_quality(self.link.uid, choice))
        self.link.name = "MyClip.mp4"
        source = self._choose("auto")
        self.assertTrue(self.grabber.set_quality(self.link.uid, source))
        self.assertEqual(self.link.name, "MyClip.mp4")
        self.assertTrue(self.grabber.set_quality(self.link.uid, None))
        self.assertEqual(self.link.name, "MyClip.mp4")


class ManagerQualityTest(unittest.TestCase):
    """Quality can be picked for a queued link in the Downloads list."""

    def setUp(self) -> None:
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self.tmpdir = tempfile.mkdtemp(prefix="jdlite-manager-quality-")
        self.tmp = Path(self.tmpdir)
        self.store = mock.patch.object(
            DownloadManager, "_store_path",
            return_value=self.tmp / "downloads.json")
        self.store.start()
        self.manager = DownloadManager(
            Settings(download_dir=self.tmpdir),
            AccountStore(self.tmp / "accounts.json"), StatsTracker())

    def tearDown(self) -> None:
        self.manager.shutdown()
        self.store.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _link(self):
        package = self.manager.add_package("Clip")
        return self.manager.add_link(
            package, url="https://www.youtube.com/watch?v=abc", name="Clip.webm",
            engine="ytdlp", meta={"media": {"title": "Clip",
                                             "formats": QUALITY_FORMATS}})

    def test_queued_link_quality_updates_meta_name_and_path(self):
        link = self._link()
        old_path = link.path
        choice = {"format": "137+140/137", "container": "mp4", "ext": "mp4",
                  "label": "1080p · mp4", "video_id": "137", "audio": "140",
                  "size": 1_100_000}
        self.assertTrue(self.manager.set_quality(link.uid, choice))
        self.assertEqual(link.meta["quality"]["format"], "137+140/137")
        self.assertEqual(link.name, "Clip.mp4")
        self.assertEqual(Path(link.path), self.tmp / "Clip" / "Clip.mp4")
        self.assertNotIn(old_path, self.manager._taken_paths)
        self.assertEqual(link.size, 1_100_000)

    def test_source_container_keeps_the_queued_name_and_path(self):
        link = self._link()
        self.assertTrue(self.manager.set_quality(link.uid, {
            "format": "137+140/137", "container": "auto", "ext": "",
            "label": "1080p · source", "video_id": "137", "audio": "140"}))
        self.assertEqual(link.name, "Clip.webm")
        self.assertEqual(Path(link.path), self.tmp / "Clip" / "Clip.webm")

    def test_quality_change_keeps_pinned_link_folder(self):
        link = self._link()
        chosen = self.tmp / "chosen"
        chosen.mkdir()
        self.assertEqual(
            self.manager.change_link_location([link.uid], str(chosen)), 1)
        self.assertEqual(link.folder, str(chosen))
        self.assertEqual(Path(link.path), chosen / "Clip.webm")
        self.assertTrue(self.manager.set_quality(link.uid, {
            "format": "137+140/137", "container": "mp4", "ext": "mp4",
            "label": "1080p · mp4", "size": 1_100_000}))
        self.assertEqual(link.name, "Clip.mp4")
        self.assertEqual(Path(link.path), chosen / "Clip.mp4")
        self.assertEqual(link.folder, str(chosen))

    def test_quality_is_shown_in_the_download_row(self):
        link = self._link()
        self.assertTrue(self.manager.set_quality(link.uid, {
            "format": "137+140/137", "container": "mp4", "ext": "mp4",
            "label": "1080p · mp4", "size": 1_100_000}))
        tree = DownloadTree(self.manager, COLORS)
        tree.rebuild()
        self.assertIn("1080p · mp4", tree._link_items[link.uid].text(COL_COMMENT))

    def test_fallback_container_updates_the_quality_label(self):
        link = self._link()
        self.assertTrue(self.manager.set_quality(link.uid, {
            "format": "137+140/137", "container": "mp4", "ext": "mp4",
            "label": "1080p · mp4", "size": 1_100_000}))
        package = self.manager.lookup(link.uid)[0]
        target = self.tmp / "Clip" / "Clip.mkv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"media")
        self.manager._on_done(package, link, str(target), 5, {})
        self.assertEqual(link.name, "Clip.mkv")
        self.assertEqual(link.meta["quality"]["ext"], "mkv")
        self.assertEqual(link.meta["quality"]["label"], "1080p · mkv")
        self.assertEqual(link.state, State.FINISHED)

    def test_started_link_cannot_change_quality(self):
        link = self._link()
        choice = {"format": "137+140/137", "container": "mp4", "ext": "mp4",
                  "label": "1080p · mp4"}
        self.assertTrue(self.manager.set_quality(link.uid, choice))
        link.state = State.ACTIVE
        self.assertFalse(self.manager.set_quality(link.uid, choice))
        link.state = State.QUEUED
        self.assertTrue(self.manager.set_quality(link.uid, None))
        self.assertNotIn("quality", link.meta)
        self.assertEqual(link.name, "Clip.webm")


if __name__ == "__main__":
    unittest.main()
