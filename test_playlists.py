"""Unit tests for playlist targets, the IST lookback window, and cross-source dedupe.

yt-dlp is mocked at the subprocess boundary (`yt_summarize._run_yt_dlp`), so the
real listing / date-parsing code runs but nothing is scraped.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from argparse import Namespace
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import yt_summarize as yts
from token_usage import IST, DEFAULT_LOOKBACK_DAYS, ist_content_window

PLAYLIST_ID = "PLfa0eRI2uIaSLKS5xFyOIwMPTAhhJHCfb"
PLAYLIST_URL = f"https://www.youtube.com/playlist?list={PLAYLIST_ID}"
PLAYLIST_TITLE = "Macro: India / Oil"
CHANNEL_URL = "https://www.youtube.com/@TheDuran"
CONTENT_DAY = date(2026, 8, 25)


def ist_epoch(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=IST).timestamp())


def meta_entry(ts: int, title: str, *, duration: int = 600, live: str = "not_live") -> dict:
    return {"ts": ts, "title": title, "duration": duration, "live": live}


class FakeYtDlp:
    """Stand-in for `_run_yt_dlp`: flat listings plus `--print` upload metadata."""

    def __init__(self, listings: dict[str, list[dict]], meta: dict[str, dict]) -> None:
        self.listings = listings
        self.meta = meta
        self.listed_urls: list[str] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if "--flat-playlist" in args:
            url = args[-1]
            self.listed_urls.append(url)
            entries = self.listings.get(url)
            if entries is None:
                return subprocess.CompletedProcess(args, 1, "", f"404 for {url}")
            body = "\n".join(json.dumps(e, ensure_ascii=False) for e in entries)
            return subprocess.CompletedProcess(args, 0, body, "")
        if "--print" in args:
            lines = []
            for arg in args:
                m = re.search(r"v=([A-Za-z0-9_-]{11})", arg)
                if not m:
                    continue
                info = self.meta.get(m.group(1))
                if info is None:
                    continue
                lines.append(
                    "\t".join(
                        [
                            m.group(1),
                            str(info["ts"]),
                            datetime.fromtimestamp(info["ts"], tz=IST).strftime("%Y%m%d"),
                            info["live"],
                            str(info["duration"]),
                            info["title"],
                        ]
                    )
                )
            return subprocess.CompletedProcess(args, 0, "\n".join(lines), "")
        raise AssertionError(f"unexpected yt-dlp call: {args}")


def flat_entry(vid: str, title: str, *, playlist_title: str | None = None) -> dict:
    entry = {"id": vid, "title": title, "_type": "url"}
    if playlist_title is not None:
        entry["playlist_title"] = playlist_title
        entry["playlist"] = playlist_title
    return entry


class PlaylistDetectionTests(unittest.TestCase):
    def test_playlist_url_is_a_playlist_not_a_channel(self) -> None:
        self.assertTrue(yts.is_playlist_target(PLAYLIST_URL))
        self.assertFalse(yts.is_channel_target(PLAYLIST_URL))
        self.assertTrue(yts.is_listing_target(PLAYLIST_URL))
        self.assertEqual(yts.playlist_id(PLAYLIST_URL), PLAYLIST_ID)

    def test_playlist_url_is_not_a_single_video(self) -> None:
        with self.assertRaises(yts.SummarizerError):
            yts.extract_video_id(PLAYLIST_URL)

    def test_watch_url_with_list_param_is_a_single_video(self) -> None:
        url = f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list={PLAYLIST_ID}&index=3"
        self.assertFalse(yts.is_playlist_target(url))
        self.assertFalse(yts.is_channel_target(url))
        self.assertFalse(yts.is_listing_target(url))
        self.assertIsNone(yts.playlist_id(url))
        self.assertEqual(yts.extract_video_id(url), "dQw4w9WgXcQ")

    def test_channels_and_handles_are_not_playlists(self) -> None:
        for target in (CHANNEL_URL, "@TheDuran", "https://www.youtube.com/c/Foo"):
            with self.subTest(target=target):
                self.assertFalse(yts.is_playlist_target(target))
                self.assertTrue(yts.is_channel_target(target))

    def test_channel_playlists_tab_is_not_a_playlist_target(self) -> None:
        url = "https://www.youtube.com/@TheDuran/playlists"
        self.assertFalse(yts.is_playlist_target(url))
        self.assertEqual(
            yts.channel_videos_tab_url(url), "https://www.youtube.com/@TheDuran/videos"
        )

    def test_videos_tab_url_refuses_playlists(self) -> None:
        with self.assertRaises(yts.SummarizerError):
            yts.channel_videos_tab_url(PLAYLIST_URL)

    def test_canonical_playlist_url_drops_extra_params(self) -> None:
        messy = f"https://m.youtube.com/playlist?list={PLAYLIST_ID}&si=abc"
        self.assertEqual(yts.playlist_url(messy), PLAYLIST_URL)

    def test_channel_slug_has_a_playlist_branch(self) -> None:
        self.assertEqual(yts.channel_slug(PLAYLIST_URL), PLAYLIST_ID)
        self.assertEqual(yts.channel_slug(CHANNEL_URL), "TheDuran")


class PlaylistFolderNameTests(unittest.TestCase):
    def test_title_is_sanitized_for_windows(self) -> None:
        self.assertEqual(
            yts.playlist_folder_name(PLAYLIST_ID, 'Macro: India / Oil <2026>?'),
            "Macro India Oil 2026",
        )

    def test_title_comes_from_flat_entries(self) -> None:
        entries = [
            flat_entry("aaaaaaaaaaa", "One", playlist_title=PLAYLIST_TITLE),
            flat_entry("bbbbbbbbbbb", "Two", playlist_title=PLAYLIST_TITLE),
        ]
        self.assertEqual(yts.playlist_title_from_entries(entries), PLAYLIST_TITLE)

    def test_missing_title_falls_back_to_playlist_id(self) -> None:
        self.assertEqual(yts.playlist_title_from_entries([flat_entry("a" * 11, "One")]), "")
        with patch.object(yts, "log") as logged:
            self.assertEqual(yts.playlist_folder_name(PLAYLIST_ID, ""), PLAYLIST_ID)
        self.assertTrue(
            any("WARNING" in str(c.args[0]) for c in logged.call_args_list),
            "missing playlist title should log a warning",
        )

    def test_marker_round_trip_and_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "Macro India Oil"
            folder.mkdir()
            (root / "TheDuran").mkdir()
            yts.write_playlist_marker(folder, PLAYLIST_ID, PLAYLIST_TITLE, PLAYLIST_URL)
            self.assertTrue(yts.is_playlist_folder(folder))
            self.assertFalse(yts.is_playlist_folder(root / "TheDuran"))
            marker = yts.read_playlist_marker(folder)
            self.assertEqual(marker["playlist_id"], PLAYLIST_ID)
            self.assertEqual(marker["playlist_title"], PLAYLIST_TITLE)
            self.assertEqual(yts.find_playlist_folder(root, PLAYLIST_ID), folder)
            self.assertIsNone(yts.find_playlist_folder(root, "PLnope"))


class PlaylistListingTests(unittest.TestCase):
    def setUp(self) -> None:
        # Explicit 2-day override so the fixtures can straddle a window boundary.
        self.window = ist_content_window(CONTENT_DAY, 2)  # 24 Aug 00:00 <= t < 26 Aug 00:00 IST

    def test_lists_the_playlist_url_directly(self) -> None:
        fake = FakeYtDlp(
            {PLAYLIST_URL: [flat_entry("aaaaaaaaaaa", "In window", playlist_title=PLAYLIST_TITLE)]},
            {"aaaaaaaaaaa": meta_entry(ist_epoch(2026, 8, 25, 9), "In window")},
        )
        with patch.object(yts, "_run_yt_dlp", fake):
            videos, title = yts.list_recent_playlist_videos(PLAYLIST_URL, 2, window=self.window)
        self.assertEqual(fake.listed_urls, [PLAYLIST_URL])
        self.assertEqual(title, PLAYLIST_TITLE)
        self.assertEqual([v["id"] for v in videos], ["aaaaaaaaaaa"])

    def test_date_filter_excludes_out_of_window_entries(self) -> None:
        entries = [
            flat_entry("aaaaaaaaaaa", "Too old", playlist_title=PLAYLIST_TITLE),
            flat_entry("bbbbbbbbbbb", "Day one", playlist_title=PLAYLIST_TITLE),
            flat_entry("ccccccccccc", "Too new", playlist_title=PLAYLIST_TITLE),
            flat_entry("ddddddddddd", "Day two", playlist_title=PLAYLIST_TITLE),
        ]
        meta = {
            "aaaaaaaaaaa": meta_entry(ist_epoch(2026, 8, 20, 10), "Too old"),
            "bbbbbbbbbbb": meta_entry(ist_epoch(2026, 8, 24, 0, 0), "Day one"),
            "ccccccccccc": meta_entry(ist_epoch(2026, 8, 26, 0, 0), "Too new"),
            "ddddddddddd": meta_entry(ist_epoch(2026, 8, 25, 23, 59), "Day two"),
        }
        fake = FakeYtDlp({PLAYLIST_URL: entries}, meta)
        with patch.object(yts, "_run_yt_dlp", fake):
            videos, _ = yts.list_recent_playlist_videos(PLAYLIST_URL, 2, window=self.window)
        self.assertEqual([v["id"] for v in videos], ["bbbbbbbbbbb", "ddddddddddd"])

    def test_old_entry_does_not_stop_the_scan(self) -> None:
        """Playlists are in curator order, so there is no newest-first early break."""
        entries = [
            flat_entry("aaaaaaaaaaa", "Ancient", playlist_title=PLAYLIST_TITLE),
            flat_entry("bbbbbbbbbbb", "Recent", playlist_title=PLAYLIST_TITLE),
        ]
        meta = {
            "aaaaaaaaaaa": meta_entry(ist_epoch(2024, 1, 2, 10), "Ancient"),
            "bbbbbbbbbbb": meta_entry(ist_epoch(2026, 8, 25, 10), "Recent"),
        }
        fake = FakeYtDlp({PLAYLIST_URL: entries}, meta)
        with patch.object(yts, "_run_yt_dlp", fake):
            videos, _ = yts.list_recent_playlist_videos(PLAYLIST_URL, 2, window=self.window)
        self.assertEqual([v["id"] for v in videos], ["bbbbbbbbbbb"])

    def test_channel_listing_still_stops_at_the_first_old_video(self) -> None:
        videos_url = yts.channel_videos_tab_url(CHANNEL_URL)
        entries = [
            flat_entry("aaaaaaaaaaa", "Recent"),
            flat_entry("bbbbbbbbbbb", "Ancient"),
            flat_entry("ccccccccccc", "Also recent but listed below"),
        ]
        meta = {
            "aaaaaaaaaaa": meta_entry(ist_epoch(2026, 8, 25, 10), "Recent"),
            "bbbbbbbbbbb": meta_entry(ist_epoch(2024, 1, 2, 10), "Ancient"),
            "ccccccccccc": meta_entry(ist_epoch(2026, 8, 24, 10), "Also recent but listed below"),
        }
        fake = FakeYtDlp({videos_url: entries}, meta)
        with patch.object(yts, "_run_yt_dlp", fake):
            videos = yts.list_recent_channel_videos(CHANNEL_URL, 2, window=self.window)
        self.assertEqual([v["id"] for v in videos], ["aaaaaaaaaaa"])

    def test_inspect_limit_is_passed_to_yt_dlp(self) -> None:
        fake = FakeYtDlp(
            {PLAYLIST_URL: [flat_entry("aaaaaaaaaaa", "One", playlist_title=PLAYLIST_TITLE)]},
            {"aaaaaaaaaaa": meta_entry(ist_epoch(2026, 8, 25, 9), "One")},
        )
        captured: list[list[str]] = []

        def spy(args: list[str]) -> subprocess.CompletedProcess[str]:
            captured.append(list(args))
            return fake(args)

        with patch.object(yts, "_run_yt_dlp", spy):
            yts.list_recent_playlist_videos(PLAYLIST_URL, 2, window=self.window)
        listing = next(a for a in captured if "--flat-playlist" in a)
        self.assertEqual(
            listing[listing.index("--playlist-end") + 1], str(yts.CHANNEL_INSPECT_LIMIT)
        )


def write_summary(folder: Path, ymd: str, slug: str, vid: str, author: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{ymd}_{slug}_{vid}.md"
    path.write_text(
        f"\U0001f3ac {slug.replace('_', ' ')} - {author}\n"
        f"https://youtu.be/{vid}\n(summary via captions)\n\n"
        "TL;DR: Something happened in oil markets.\n\n"
        "Key points:\n- Brent moved.\n",
        encoding="utf-8",
    )
    return path


class DigestSourceLabelTests(unittest.TestCase):
    def test_playlist_folder_name_is_the_digest_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            playlist_dir = root / "Macro India Oil"
            write_summary(playlist_dir, "20260825", "Oil_reserves", "aaaaaaaaaaa", "Some Channel")
            yts.write_playlist_marker(playlist_dir, PLAYLIST_ID, PLAYLIST_TITLE, PLAYLIST_URL)
            write_summary(root / "TheDuran", "20260825", "Ukraine", "bbbbbbbbbbb", "The Duran")

            items = yts.collect_digest_items(
                root,
                2,
                [CHANNEL_URL, PLAYLIST_URL],
                content_day=CONTENT_DAY,
                lookback_days=2,
            )
        sources = sorted(it["channel"] for it in items)
        self.assertEqual(sources, ["Macro India Oil", "The Duran"])

    def test_digest_covers_both_days_of_the_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "TheDuran"
            write_summary(folder, "20260824", "Day_one", "aaaaaaaaaaa", "The Duran")
            write_summary(folder, "20260825", "Day_two", "bbbbbbbbbbb", "The Duran")
            write_summary(folder, "20260823", "Day_zero", "ccccccccccc", "The Duran")

            two_day = yts.collect_digest_items(
                root, 2, [CHANNEL_URL], content_day=CONTENT_DAY, lookback_days=2
            )
            one_day = yts.collect_digest_items(
                root, 1, [CHANNEL_URL], content_day=CONTENT_DAY, lookback_days=1
            )
        self.assertEqual(
            sorted(it["video_id"] for it in two_day), ["aaaaaaaaaaa", "bbbbbbbbbbb"]
        )
        self.assertEqual([it["video_id"] for it in one_day], ["bbbbbbbbbbb"])

    def test_default_lookback_digest_matches_only_the_content_day(self) -> None:
        """The multi-day prefix match must collapse to one prefix at the default."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "TheDuran"
            write_summary(folder, "20260825", "Content_day", "aaaaaaaaaaa", "The Duran")
            write_summary(folder, "20260824", "Day_before", "bbbbbbbbbbb", "The Duran")
            write_summary(folder, "20260826", "Day_after", "ccccccccccc", "The Duran")

            items = yts.collect_digest_items(
                root, DEFAULT_LOOKBACK_DAYS, [CHANNEL_URL], content_day=CONTENT_DAY
            )
        self.assertEqual([it["video_id"] for it in items], ["aaaaaaaaaaa"])

    def test_playlist_folder_is_resolved_from_the_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            playlist_dir = root / "Macro India Oil"
            playlist_dir.mkdir()
            yts.write_playlist_marker(playlist_dir, PLAYLIST_ID, PLAYLIST_TITLE, PLAYLIST_URL)
            (root / "Unrelated").mkdir()
            dirs = yts._digest_channel_dirs(root, [PLAYLIST_URL])
        self.assertEqual(dirs, [playlist_dir])


def summarizer_args(save_dir: Path, channels_file: Path) -> Namespace:
    start, end = ist_content_window(CONTENT_DAY, 2)
    return Namespace(
        url=None,
        channels=str(channels_file),
        days=2,
        ist_yesterday=False,
        date=CONTENT_DAY.isoformat(),
        content_window=(start, end),
        max_minutes=90,
        model="test-model",
        lang="en",
        no_telegram=True,
        save_dir=str(save_dir),
        whisper_model=None,
        keep_audio=False,
        request_delay=0.0,
        caption_delay=0.0,
        channel_delay=0.0,
        max_retries=0,
        digest=False,
        digest_docx=None,
        no_auto_digest=True,
    )


class DedupeTests(unittest.TestCase):
    def test_existing_summary_in_another_folder_is_not_redone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = write_summary(
                root / "TheDuran", "20260825", "Oil", "aaaaaaaaaaa", "The Duran"
            )
            playlist_dir = root / "Macro India Oil"
            playlist_dir.mkdir()
            found = yts.find_summary_in_other_folders("aaaaaaaaaaa", root, playlist_dir)
            self.assertEqual(found, existing)

            with patch.object(yts, "log") as logged:
                skipped = yts.maybe_skip_video("aaaaaaaaaaa", "Oil", playlist_dir, root)
            self.assertEqual(skipped, existing)
            self.assertTrue(existing.is_file(), "the original file must stay where it is")
            self.assertEqual(list(playlist_dir.glob("*.md")), [])
            self.assertTrue(
                any("SKIP duplicate" in str(c.args[0]) for c in logged.call_args_list),
                "a cross-folder skip should be logged",
            )

    def test_same_video_in_playlist_and_channel_is_queued_once(self) -> None:
        shared = "aaaaaaaaaaa"
        channel_only = "bbbbbbbbbbb"
        videos_url = yts.channel_videos_tab_url(CHANNEL_URL)
        fake = FakeYtDlp(
            {
                videos_url: [
                    flat_entry(shared, "Shared video"),
                    flat_entry(channel_only, "Channel only"),
                ],
                PLAYLIST_URL: [flat_entry(shared, "Shared video", playlist_title=PLAYLIST_TITLE)],
            },
            {
                shared: meta_entry(ist_epoch(2026, 8, 25, 9), "Shared video"),
                channel_only: meta_entry(ist_epoch(2026, 8, 24, 9), "Channel only"),
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channels_file = root / "channels.txt"
            channels_file.write_text(f"{CHANNEL_URL}\n{PLAYLIST_URL}\n", encoding="utf-8")
            args = summarizer_args(root / "summaries", channels_file)
            with patch.object(yts, "_run_yt_dlp", fake), patch.object(
                yts, "acquire_transcript", return_value=("words words", "captions", False)
            ):
                jobs, totals = yts.collect_all_channels(args)
            playlist_dir = (root / "summaries") / "Macro India Oil"
            self.assertTrue(playlist_dir.is_dir())
            self.assertTrue(yts.is_playlist_folder(playlist_dir))
        queued = [j.video_id for j in jobs if j.transcript]
        self.assertEqual(sorted(queued), [shared, channel_only])
        self.assertEqual(queued.count(shared), 1)
        self.assertEqual(totals["skipped_duplicate"], 1)


if __name__ == "__main__":
    unittest.main()
