"""Focused tests for the automatic-move extension policy."""
from __future__ import annotations

import unittest

from jdlite.automove import (
    AutoMovePolicy,
    link_extension,
    parse_extensions,
)
from jdlite.config import Settings
from jdlite.grabber import GrabLink, GrabPackage


def _package(*links: GrabLink) -> GrabPackage:
    return GrabPackage(key="mixed", name="Mixed", links=list(links))


def _link(name: str, url: str, uid: str | None = None) -> GrabLink:
    return GrabLink(url=url, name=name, host="example.com", uid=uid or "")


class ExtensionParsingTest(unittest.TestCase):
    def test_parse_accepts_ui_forms_and_deduplicates(self):
        self.assertEqual(
            parse_extensions(" MP4, .pdf; mp4\n.mkv "),
            (["mp4", "pdf", "mkv"], []))
        self.assertEqual(parse_extensions(["MOVIE", ".MP4", "pdf"]),
                         (["movie", "mp4", "pdf"], []))
        self.assertEqual(parse_extensions(None), ([], []))
        self.assertEqual(parse_extensions(""), ([], []))
        self.assertEqual(parse_extensions("bad/type, ., ---")[0], [])

    def test_wildcard_spellings_are_accepted(self):
        self.assertEqual(parse_extensions("*.MP4, *pdf, mkv*"),
                         (["mp4", "pdf", "mkv"], []))
        self.assertEqual(parse_extensions("*.MP4, .PDF"),
                         (["mp4", "pdf"], []))

    def test_invalid_tokens_are_reported_separately(self):
        self.assertEqual(parse_extensions("mp4, bad/type, 2024!"),
                         (["mp4"], ["bad/type", "2024!"]))

    def test_non_string_list_members_are_invalid(self):
        self.assertEqual(parse_extensions([1, None, "*.MP4"]),
                         (["mp4"], ["1", "None"]))
        self.assertEqual(parse_extensions([1])[0], [])

    def test_every_token_is_parsed_and_reported(self):
        tokens = [f"ext{i}" for i in range(40)]
        valid, invalid = parse_extensions(", ".join(tokens) + ", bad/type")
        self.assertEqual(valid, tokens)
        self.assertEqual(invalid, ["bad/type"])

    def test_name_extension_is_case_insensitive(self):
        self.assertEqual(
            link_extension(_link("MOVIE.MP4", "https://example.com/watch")),
            "mp4")

    def test_url_path_with_query_and_fragment_is_used_when_name_is_blank(self):
        self.assertEqual(
            link_extension(_link(
                "", "https://example.com/files/Report.PDF?token=1#page=2")),
            "pdf")

    def test_extensionless_name_and_url_have_no_extension(self):
        self.assertEqual(
            link_extension(_link("README", "https://example.com/download")),
            "")
        self.assertEqual(
            link_extension(_link("", "https://example.com/")),
            "")

    def test_name_extension_wins_over_url_extension(self):
        self.assertEqual(
            link_extension(_link("movie.mkv", "https://example.com/movie.mp4")),
            "mkv")

    def test_title_like_name_suffix_falls_back_to_url(self):
        self.assertEqual(
            link_extension(_link(
                "My Video 2024.1080p", "https://example.com/movie.MP4?x=1")),
            "mp4")
        self.assertEqual(
            link_extension(_link(
                "Movie.2024", "https://example.com/movie.mkv")),
            "mkv")
        self.assertEqual(
            link_extension(_link(
                "archive.tar.gz", "https://example.com/archive.zip")),
            "gz")

    def test_release_tag_name_suffix_falls_back_to_url(self):
        for name in ("Movie.2024.WEB-DL", "Movie.2024.x265",
                     "Movie.2024.HDR", "Movie.2024.10bit"):
            with self.subTest(name=name):
                self.assertEqual(
                    link_extension(_link(
                        name, "https://example.com/movie.MP4")), "mp4")
        # A real final extension still wins over the URL.
        self.assertEqual(
            link_extension(_link(
                "Movie.2024.WEB-DL.mkv", "https://example.com/movie.MP4")),
            "mkv")

    def test_real_media_extensions_win_over_url(self):
        for name in ("song.aac", "audio.ac3", "clip.dts", "clip.av1",
                     "stream.hevc", "raw.h264", "raw.h265", "video.dv"):
            with self.subTest(name=name):
                self.assertEqual(
                    link_extension(_link(
                        name, "https://example.com/watch.mp4")),
                    name.rsplit(".", 1)[1])

    def test_url_fallback_for_extensionless_name(self):
        self.assertEqual(
            link_extension(_link(
                "download", "https://example.com/media/clip.MP4?token=1")),
            "mp4")
        self.assertEqual(
            link_extension(_link(
                "download",
                "https://example.com/get?file=Movie.MP4&token=1")),
            "mp4")


class AutoMovePolicyTest(unittest.TestCase):
    def setUp(self):
        self.mp4 = _link("MOVIE.MP4", "https://example.com/movie.mp4?token=1",
                         "mp4")
        self.pdf = _link("doc.pdf", "https://example.com/doc.pdf", "pdf")
        self.zip = _link("archive.zip", "https://example.com/archive.zip", "zip")
        self.txt = _link("notes.txt", "https://example.com/notes.txt", "txt")
        self.no_ext = _link("README", "https://example.com/download", "readme")
        self.package = _package(self.mp4, self.pdf, self.zip, self.txt,
                                self.no_ext)

    def test_empty_allowlist_allows_every_link(self):
        policy = AutoMovePolicy.from_setting("")
        self.assertEqual(
            policy.eligible(
                {"mp4", "pdf", "zip", "txt", "readme"}, [self.package]),
            {"mp4", "pdf", "zip", "txt", "readme"})
        self.assertEqual(policy.eligible({"missing"}, [self.package]), set())

    def test_allowlist_selects_matching_links_only(self):
        policy = AutoMovePolicy.from_setting("mp4, .PDF")
        self.assertEqual(
            policy.eligible(
                {"mp4", "pdf", "zip", "txt", "readme"}, [self.package]),
            {"mp4", "pdf"})

    def test_permanent_filter_exclusion_is_always_applied(self):
        policy = AutoMovePolicy.from_setting("mp4, pdf, zip")
        self.assertEqual(
            policy.eligible(
                {"mp4", "pdf", "zip"}, [self.package], excluded_uids={"zip"}),
            {"mp4", "pdf"})

    def test_no_match_returns_nothing(self):
        policy = AutoMovePolicy.from_setting("exe")
        self.assertEqual(
            policy.eligible(
                {"mp4", "pdf", "zip", "txt", "readme"}, [self.package]),
            set())

    def test_invalid_allowlist_fails_closed(self):
        policy = AutoMovePolicy.from_setting("mp4, bad/type")
        self.assertTrue(policy.invalid)
        self.assertEqual(
            policy.eligible(
                {"mp4", "pdf", "zip", "txt", "readme"}, [self.package]),
            set())
        self.assertFalse(policy.allows(self.mp4))

    def test_missing_added_uid_is_not_moved(self):
        policy = AutoMovePolicy.from_setting("mp4")
        self.assertEqual(
            policy.eligible({"missing", "mp4"}, [self.package]),
            {"mp4"})

    def test_policy_normalizes_direct_construction(self):
        policy = AutoMovePolicy(extensions=frozenset({"MP4", ".Pdf"}))
        self.assertEqual(policy.extensions, frozenset({"mp4", "pdf"}))


class SettingsRoundTripTest(unittest.TestCase):
    def test_default_is_empty_and_preserves_move_all(self):
        self.assertEqual(Settings().auto_move_extensions, [])
        self.assertFalse(Settings().auto_move_extensions_invalid)
        self.assertEqual(Settings.from_dict({}).auto_move_extensions, [])
        self.assertFalse(Settings.from_dict({}).auto_move_extensions_invalid)

    def test_from_dict_normalizes_legacy_string_and_list(self):
        self.assertEqual(
            Settings.from_dict({
                "auto_move_extensions": "MP4, .pdf, mp4"}).auto_move_extensions,
            ["mp4", "pdf"])
        self.assertEqual(
            Settings.from_dict({
                "auto_move_extensions": ["MOVIE", ".PDF"]}).auto_move_extensions,
            ["movie", "pdf"])

    def test_wildcard_setting_is_normalized(self):
        settings = Settings(auto_move_extensions="*.MP4, .pdf")
        self.assertEqual(settings.auto_move_extensions, ["mp4", "pdf"])
        self.assertFalse(settings.auto_move_extensions_invalid)

    def test_invalid_stored_setting_fails_closed_and_round_trips(self):
        settings = Settings.from_dict({"auto_move_extensions": "mp4/bad"})
        self.assertEqual(settings.auto_move_extensions, [])
        self.assertTrue(settings.auto_move_extensions_invalid)
        self.assertEqual(settings.auto_move_extensions_raw, "mp4/bad")
        persisted = settings.to_dict()
        self.assertNotIn("auto_move_extensions_raw", persisted)
        self.assertEqual(persisted["auto_move_extensions"], "mp4/bad")
        reloaded = Settings.from_dict(persisted)
        self.assertTrue(reloaded.auto_move_extensions_invalid)
        self.assertEqual(reloaded.auto_move_extensions_raw, "mp4/bad")
        policy = AutoMovePolicy.from_setting(
            reloaded.auto_move_extensions,
            invalid=reloaded.auto_move_extensions_invalid)
        self.assertEqual(policy.eligible({"a"}, []), set())

    def test_malformed_persisted_setting_is_invalid(self):
        settings = Settings.from_dict({"auto_move_extensions": {"bad": 1}})
        self.assertEqual(settings.auto_move_extensions, [])
        self.assertTrue(settings.auto_move_extensions_invalid)
        self.assertEqual(settings.auto_move_extensions_raw, {"bad": 1})
        self.assertEqual(settings.to_dict()["auto_move_extensions"],
                         {"bad": 1})

    def test_non_string_list_setting_fails_closed(self):
        settings = Settings.from_dict({"auto_move_extensions": [1]})
        self.assertEqual(settings.auto_move_extensions, [])
        self.assertTrue(settings.auto_move_extensions_invalid)
        self.assertEqual(settings.auto_move_extensions_raw, [1])
        self.assertEqual(settings.to_dict()["auto_move_extensions"], [1])
        policy = AutoMovePolicy.from_setting(
            settings.auto_move_extensions,
            invalid=settings.auto_move_extensions_invalid)
        self.assertEqual(policy.eligible({"a"}, []), set())

    def test_to_dict_persists_normalized_list(self):
        settings = Settings(auto_move_extensions="MP4, .pdf")
        self.assertEqual(settings.auto_move_extensions, ["mp4", "pdf"])
        self.assertFalse(settings.auto_move_extensions_invalid)
        self.assertEqual(settings.to_dict()["auto_move_extensions"],
                         ["mp4", "pdf"])


if __name__ == "__main__":
    unittest.main()
