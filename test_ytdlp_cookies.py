"""Unit tests for yt-dlp cookie / sleep env wiring. No network, no real cookies."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yt_summarize as yts


def _clear_cookie_env() -> None:
    for key in (
        "YTDLP_COOKIES_FROM_BROWSER",
        "YTDLP_COOKIES_FILE",
        "YTDLP_SLEEP_REQUESTS",
    ):
        os.environ.pop(key, None)


class CookieArgsTests(unittest.TestCase):
    def setUp(self) -> None:
        yts._YTDLP_AUTH_LOGGED = False
        _clear_cookie_env()

    def tearDown(self) -> None:
        _clear_cookie_env()

    def test_unset_returns_empty(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YTDLP_COOKIES_FROM_BROWSER", None)
            os.environ.pop("YTDLP_COOKIES_FILE", None)
            os.environ.pop("YTDLP_SLEEP_REQUESTS", None)
            self.assertEqual(yts._ytdlp_cookie_args(), [])
            self.assertEqual(yts._ytdlp_sleep_args(), ["--sleep-requests", "5"])
            self.assertFalse(yts._ytdlp_cookies_configured())

    def test_browser_edge(self) -> None:
        with patch.dict(
            os.environ,
            {"YTDLP_COOKIES_FROM_BROWSER": "edge"},
            clear=False,
        ):
            os.environ.pop("YTDLP_COOKIES_FILE", None)
            self.assertEqual(
                yts._ytdlp_cookie_args(),
                ["--cookies-from-browser", "edge"],
            )
            self.assertTrue(yts._ytdlp_cookies_configured())

    def test_browser_profile_passed_through(self) -> None:
        with patch.dict(
            os.environ,
            {"YTDLP_COOKIES_FROM_BROWSER": "chrome:Profile 1"},
            clear=False,
        ):
            os.environ.pop("YTDLP_COOKIES_FILE", None)
            self.assertEqual(
                yts._ytdlp_cookie_args(),
                ["--cookies-from-browser", "chrome:Profile 1"],
            )

    def test_cookies_file_wins_over_browser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cookies.txt"
            path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {
                    "YTDLP_COOKIES_FILE": str(path),
                    "YTDLP_COOKIES_FROM_BROWSER": "chrome",
                },
                clear=False,
            ):
                self.assertEqual(yts._ytdlp_cookie_args(), ["--cookies", str(path)])

    def test_missing_cookies_file_raises(self) -> None:
        missing = Path(tempfile.gettempdir()) / "cr_workflow_no_such_cookies.txt"
        if missing.exists():
            missing.unlink()
        with patch.dict(os.environ, {"YTDLP_COOKIES_FILE": str(missing)}, clear=False):
            with self.assertRaises(yts.SummarizerError) as ctx:
                yts._ytdlp_cookie_args()
            self.assertIn("not found", str(ctx.exception))

    def test_sleep_requests(self) -> None:
        with patch.dict(os.environ, {"YTDLP_SLEEP_REQUESTS": "1"}, clear=False):
            self.assertEqual(yts._ytdlp_sleep_args(), ["--sleep-requests", "1"])
        with patch.dict(os.environ, {"YTDLP_SLEEP_REQUESTS": "0"}, clear=False):
            self.assertEqual(yts._ytdlp_sleep_args(), [])
        with patch.dict(os.environ, {"YTDLP_SLEEP_REQUESTS": "nope"}, clear=False):
            self.assertEqual(yts._ytdlp_sleep_args(), [])

    def test_date_batches_pause_before_each_fetch(self) -> None:
        from datetime import datetime, timedelta, timezone

        ids = ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"]
        now = datetime.now(timezone.utc)
        sleeps: list[float] = []

        def fake_meta(batch: list[str]) -> dict:
            return {
                vid: {
                    "dt": now,
                    "used_timestamp": True,
                    "title": vid,
                    "live_status": "none",
                    "duration": 60,
                }
                for vid in batch
            }

        with patch.object(yts, "CHANNEL_DATE_BATCH", 2), patch.object(
            yts, "YTDLP_DATE_BATCH_DELAY_SECONDS", 5.0
        ), patch.object(yts, "_fetch_upload_meta", side_effect=fake_meta), patch.object(
            yts.time, "sleep", side_effect=lambda s: sleeps.append(s)
        ):
            matched = yts._match_videos_in_window(
                ids,
                {i: i for i in ids},
                2,
                None,
                now - timedelta(days=2),
                newest_first=True,
            )
        self.assertEqual(sleeps, [5.0, 5.0])
        self.assertEqual(len(matched), 4)


class RunYtDlpWiresCookiesTests(unittest.TestCase):
    def setUp(self) -> None:
        yts._YTDLP_AUTH_LOGGED = False
        _clear_cookie_env()

    def tearDown(self) -> None:
        _clear_cookie_env()

    def test_run_yt_dlp_prepends_browser_cookies(self) -> None:
        captured: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            captured.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

        with patch.dict(
            os.environ,
            {"YTDLP_COOKIES_FROM_BROWSER": "edge"},
            clear=False,
        ):
            os.environ.pop("YTDLP_COOKIES_FILE", None)
            os.environ.pop("YTDLP_SLEEP_REQUESTS", None)
            with patch.object(yts.subprocess, "run", fake_run):
                proc = yts._run_yt_dlp(["--skip-download", "https://example.invalid"])
        self.assertEqual(proc.returncode, 0)
        cmd = captured[0]
        self.assertEqual(cmd[1:4], ["-m", "yt_dlp", "--cookies-from-browser"])
        self.assertEqual(cmd[4], "edge")
        self.assertIn("--skip-download", cmd)

    def test_bot_check_hint_when_cookies_unset(self) -> None:
        err = (
            "ERROR: [youtube] NES43_eF3sE: Sign in to confirm you're not a bot. "
            "Use --cookies-from-browser or --cookies for the authentication. "
            "See tips on effectively exporting YouTube cookies"
        )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YTDLP_COOKIES_FROM_BROWSER", None)
            os.environ.pop("YTDLP_COOKIES_FILE", None)
            annotated = yts._annotate_ytdlp_error(err)
        self.assertIn("YTDLP_COOKIES_FROM_BROWSER", annotated)
        self.assertIn("effectively exporting YouTube cookies", annotated)

    def test_bot_check_hint_when_cookies_set(self) -> None:
        err = "ERROR: [youtube] NES43_eF3sE: Sign in to confirm you're not a bot."
        with patch.dict(
            os.environ,
            {"YTDLP_COOKIES_FROM_BROWSER": "edge"},
            clear=False,
        ):
            annotated = yts._annotate_ytdlp_error(err)
        self.assertIn("Cookies were passed", annotated)

    def test_dpapi_hint_points_to_cookies_file(self) -> None:
        err = (
            "ERROR: Failed to decrypt with DPAPI. See  "
            "https://github.com/yt-dlp/yt-dlp/issues/10927  for more info"
        )
        annotated = yts._annotate_ytdlp_error(err)
        self.assertIn("YTDLP_COOKIES_FILE=cookies.txt", annotated)
        self.assertIn("file wins", annotated.lower())
        self.assertIn("OPERATIONS.md", annotated)

    def test_download_audio_uses_run_yt_dlp(self) -> None:
        """Audio download must not bypass the shared cookie-injecting helper."""
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            (workdir / "audio.mp3").write_bytes(b"fake")

            def fake_run(args):
                self.assertTrue(any("watch?v=abcdefghijk" in a for a in args))
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(yts, "_run_yt_dlp", fake_run):
                out = yts.download_audio("abcdefghijk", workdir)
            self.assertEqual(out, workdir / "audio.mp3")


if __name__ == "__main__":
    unittest.main()
