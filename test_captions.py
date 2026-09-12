"""Unit tests for caption VTT parsing, 429 classification, and Whisper selection."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yt_summarize as yts
import whisper_local


SAMPLE_VTT = """WEBVTT
Kind: captions
Language: en

00:00:00.080 --> 00:00:03.110
Hello world

00:00:01.590 --> 00:00:04.799
Hello world this is a test

00:00:03.000 --> 00:00:06.000 align:start position:0%
<c>this is a test of captions</c>
"""


class ParseVttTests(unittest.TestCase):
    def test_strips_headers_timestamps_and_tags(self) -> None:
        text = yts.parse_vtt(SAMPLE_VTT)
        self.assertIsNotNone(text)
        self.assertNotIn("WEBVTT", text)
        self.assertNotIn("-->", text)
        self.assertIn("Hello world", text)
        self.assertIn("this is a test of captions", text)
        self.assertNotIn("<c>", text)

    def test_empty_vtt(self) -> None:
        self.assertIsNone(yts.parse_vtt("WEBVTT\n\n"))


class CaptionTextTests(unittest.TestCase):
    def test_joins_segment_dicts(self) -> None:
        text = yts.caption_text_from_segments(
            [{"text": "One."}, {"text": "  Two  "}, {"text": ""}]
        )
        self.assertEqual(text, "One. Two")

    def test_keeps_start_and_duration(self) -> None:
        cues = yts.caption_cues_from_segments(
            [{"text": "One.", "start": 1.5, "duration": 2.0}, {"text": ""}]
        )
        self.assertEqual(cues, [{"text": "One.", "start": 1.5, "duration": 2.0}])

    def test_parse_vtt_cues_keeps_timestamps(self) -> None:
        cues = yts.parse_vtt_cues(SAMPLE_VTT)
        self.assertGreaterEqual(len(cues), 1)
        self.assertIn("start", cues[0])
        self.assertIn("duration", cues[0])
        self.assertGreaterEqual(cues[0]["start"], 0.0)


class CaptionRateLimitTests(unittest.TestCase):
    def test_real_library_ipblocked_is_retryable(self) -> None:
        from youtube_transcript_api import IpBlocked, NoTranscriptFound, TranscriptsDisabled

        self.assertTrue(yts._is_caption_rate_limit(IpBlocked("dQw4w9WgXcQ")))
        self.assertFalse(yts._is_caption_rate_limit(TranscriptsDisabled("dQw4w9WgXcQ")))

        class _FakeList:
            def __str__(self) -> str:
                return "(no tracks)"

        self.assertFalse(
            yts._is_caption_rate_limit(NoTranscriptFound("dQw4w9WgXcQ", ["en"], _FakeList()))
        )

    def test_ip_blocked_is_retryable(self) -> None:
        class IpBlocked(Exception):
            pass

        class RequestBlocked(Exception):
            pass

        class TooManyRequests(Exception):
            pass

        self.assertTrue(yts._is_caption_rate_limit(IpBlocked("nope")))
        self.assertTrue(yts._is_caption_rate_limit(RequestBlocked("nope")))
        self.assertTrue(yts._is_caption_rate_limit(TooManyRequests("nope")))

    def test_missing_captions_are_not_rate_limits(self) -> None:
        class NoTranscriptFound(Exception):
            pass

        class TranscriptsDisabled(Exception):
            pass

        self.assertFalse(yts._is_caption_rate_limit(ValueError("nope")))
        self.assertFalse(yts._is_caption_rate_limit(NoTranscriptFound("none")))
        self.assertFalse(yts._is_caption_rate_limit(TranscriptsDisabled("off")))

    def test_http_429_in_message_is_retryable(self) -> None:
        class YouTubeRequestFailed(Exception):
            def __str__(self) -> str:
                return "Request to YouTube failed: 429 Client Error"

        self.assertTrue(yts._is_caption_rate_limit(YouTubeRequestFailed()))

    def test_ytdlp_stderr_429(self) -> None:
        self.assertTrue(yts._is_ytdlp_rate_limit("ERROR: HTTP Error 429: Too Many Requests"))
        self.assertFalse(yts._is_ytdlp_rate_limit("ERROR: no subtitles"))

    def test_retry_after_from_exc_chain(self) -> None:
        class DummyHeaders(dict):
            pass

        class DummyResponse:
            def __init__(self) -> None:
                self.headers = DummyHeaders({"Retry-After": "45"})

        class DummyHttpError(Exception):
            def __init__(self) -> None:
                super().__init__("429")
                self.response = DummyResponse()

        inner = DummyHttpError()
        outer = RuntimeError("wrap")
        outer.__cause__ = inner
        self.assertEqual(yts._retry_after_from_exc(outer), 45.0)
        self.assertIsNone(yts._retry_after_from_exc(ValueError("nope")))

    def test_caption_backoff_honors_retry_after_and_bounds(self) -> None:
        with patch.object(yts.random, "uniform", return_value=0.0):
            wait = yts._caption_backoff_seconds(0, retry_after=45.0)
        self.assertGreaterEqual(wait, 15.0)
        self.assertLessEqual(wait, 120.0)
        self.assertEqual(wait, 45.0)

        with patch.object(yts.random, "uniform", return_value=0.0):
            clamped = yts._caption_backoff_seconds(0, retry_after=5.0)
        self.assertEqual(clamped, 15.0)

        with patch.object(yts.random, "uniform", return_value=0.0):
            capped = yts._caption_backoff_seconds(0, retry_after=999.0)
        self.assertEqual(capped, 120.0)

        with patch.object(yts.random, "uniform", return_value=0.0):
            first = yts._caption_backoff_seconds(0)
        self.assertEqual(first, 15.0)


class GetCaptions429Tests(unittest.TestCase):
    def test_429_is_not_mapped_to_missing_captions(self) -> None:
        class IpBlocked(Exception):
            pass

        with patch.object(yts.time, "sleep"):
            with patch.object(yts, "_ytt_fetch_once", side_effect=IpBlocked("blocked")):
                with patch.object(yts, "get_captions_ytdlp", return_value=(None, True)):
                    with self.assertRaises(yts.CaptionRateLimitError) as ctx:
                        yts.get_captions("abcdefghijk", "en")
        msg = str(ctx.exception).lower()
        self.assertIn("rate-limited captions", msg)
        self.assertNotIn("no captions", msg)

    def test_disabled_tracks_are_missing_not_rate_limited(self) -> None:
        with patch.object(yts, "_ytt_fetch_once", return_value=None):
            with patch.object(yts, "get_captions_ytdlp", return_value=(None, False)):
                text, source = yts.get_captions("abcdefghijk", "en")
        self.assertIsNone(text)
        self.assertEqual(source, "")

    def test_ytdlp_recovers_after_transcript_api_429(self) -> None:
        class IpBlocked(Exception):
            pass

        with patch.object(yts.time, "sleep"):
            with patch.object(yts, "_ytt_fetch_once", side_effect=IpBlocked("blocked")):
                with patch.object(yts, "get_captions_ytdlp", return_value=("hello from vtt", False)):
                    text, source = yts.get_captions("abcdefghijk", "en")
        self.assertEqual(text, "hello from vtt")
        self.assertEqual(source, "yt-dlp")


class FetchTranscriptTests(unittest.TestCase):
    def test_rate_limit_without_stt_is_not_no_captions(self) -> None:
        with patch.object(
            yts,
            "get_captions",
            side_effect=yts.CaptionRateLimitError("YouTube rate-limited captions for abc"),
        ):
            with patch.object(yts, "stt_available", return_value=False):
                with patch.object(yts, "GROQ_API_KEY", ""):
                    with self.assertRaises(yts.RateLimitError) as ctx:
                        yts.fetch_transcript("abcdefghijk", "en")
        msg = str(ctx.exception).lower()
        self.assertIn("rate-limited captions", msg)
        self.assertNotIn("no captions", msg)

    def test_rate_limit_with_whisper_provider_uses_whisper(self) -> None:
        with patch.object(
            yts,
            "get_captions",
            side_effect=yts.CaptionRateLimitError("YouTube rate-limited captions for abc"),
        ):
            with patch.object(yts, "stt_available", return_value=True):
                with patch.object(yts, "whisper_fallback", return_value="whispered") as whisper:
                    text, source = yts.fetch_transcript("abcdefghijk", "en")
        self.assertEqual(text, "whispered")
        self.assertEqual(source, "whisper")
        whisper.assert_called_once()

    def test_missing_captions_uses_whisper(self) -> None:
        with patch.object(yts, "get_captions", return_value=(None, "")):
            with patch.object(yts, "whisper_fallback", return_value="from audio"):
                text, source = yts.fetch_transcript("abcdefghijk", "en")
        self.assertEqual(text, "from audio")
        self.assertEqual(source, "whisper")

    def test_acquire_transcript_does_not_call_whisper(self) -> None:
        with patch.object(yts, "get_captions", return_value=(None, "")):
            with patch.object(yts, "whisper_fallback") as whisper:
                text, source, needs = yts.acquire_transcript("abcdefghijk", "en")
        whisper.assert_not_called()
        self.assertEqual(text, "")
        self.assertTrue(needs)
        self.assertEqual(source, "whisper-needed")

    def test_429_still_classified_as_captions_rate_limit(self) -> None:
        with patch.object(yts.time, "sleep"):
            with patch.object(yts, "_ytt_fetch_once", side_effect=RuntimeError("HTTP 429")):
                with patch.object(yts, "get_captions_ytdlp", return_value=(None, True)):
                    with patch.object(yts, "_is_caption_rate_limit", return_value=True):
                        with self.assertRaises(yts.CaptionRateLimitError):
                            yts.get_captions("abcdefghijk", "en")


class WhisperProviderTests(unittest.TestCase):
    def test_openrouter_transcribe_text_shapes(self) -> None:
        self.assertEqual(yts._openrouter_transcribe_text({"text": " hi "}), "hi")
        self.assertEqual(yts._openrouter_transcribe_text("plain"), "plain")
        self.assertEqual(
            yts._openrouter_transcribe_text({"output": {"text": "nested"}}),
            "nested",
        )
        self.assertEqual(yts._openrouter_transcribe_text({}), "")

    def test_stt_payload_is_base64_json_not_multipart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audio.mp3"
            path.write_bytes(b"ID3fake-bytes")
            payload = yts.openrouter_stt_payload(path)
        self.assertEqual(payload["input_audio"]["format"], "mp3")
        self.assertIn("data", payload["input_audio"])
        self.assertNotIn("file", payload)
        self.assertNotIn("language", payload)

    def test_provider_order_local_then_groq_then_openrouter(self) -> None:
        with patch.object(whisper_local, "local_whisper_available", return_value=True):
            with patch.object(yts, "GROQ_API_KEY", "gsk-test-not-a-real-key"):
                with patch.object(yts, "OPENROUTER_API_KEY", "sk-or-test-not-a-real-key"):
                    self.assertEqual(
                        yts.whisper_provider_names(),
                        ["local", "groq", "openrouter"],
                    )
        with patch.object(whisper_local, "local_whisper_available", return_value=False):
            with patch.object(yts, "GROQ_API_KEY", "gsk-test-not-a-real-key"):
                with patch.object(yts, "OPENROUTER_API_KEY", ""):
                    self.assertEqual(yts.whisper_provider_names(), ["groq"])

    def test_whisper_requires_a_provider(self) -> None:
        with patch.object(whisper_local, "local_whisper_available", return_value=False):
            with patch.object(yts, "GROQ_API_KEY", ""):
                with patch.object(yts, "OPENROUTER_API_KEY", ""):
                    with self.assertRaises(yts.SummarizerError) as ctx:
                        yts.whisper_fallback("abc")
        self.assertIn("no Whisper provider", str(ctx.exception))
        self.assertNotIn("rate-limited", str(ctx.exception).lower())

    def test_whisper_fallback_tries_local_before_groq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "audio.mp3"
            audio.write_bytes(b"fake")
            with patch.object(whisper_local, "local_whisper_available", return_value=True):
                with patch.object(yts, "GROQ_API_KEY", "gsk-test-not-a-real-key"):
                    with patch.object(yts, "OPENROUTER_API_KEY", "sk-or-test-not-a-real-key"):
                        with patch.object(yts.shutil, "which", return_value="ffmpeg"):
                            with patch.object(yts, "download_audio", return_value=audio):
                                with patch.object(
                                    whisper_local, "transcribe_file", return_value="local text"
                                ) as local:
                                    with patch.object(yts, "groq_transcribe") as groq:
                                        with patch.object(yts, "openrouter_transcribe") as ors:
                                            text = yts.whisper_fallback("abc", keep_audio=True)
            self.assertEqual(text, "local text")
            local.assert_called_once()
            groq.assert_not_called()
            ors.assert_not_called()


class WhisperCliTests(unittest.TestCase):
    def test_cli_template_substitutes_input_output(self) -> None:
        with patch.dict(
            whisper_local.os.environ,
            {"WHISPER_CLI": r"C:\tools\fw.exe --in {input} --out {output}"},
            clear=False,
        ):
            argv = whisper_local.default_cli_argv(Path("a.mp3"), Path("a.txt"))
        self.assertEqual(argv[0], r"C:\tools\fw.exe")
        self.assertIn("a.mp3", argv)
        self.assertIn("a.txt", argv)
        self.assertNotIn("{input}", " ".join(argv))


if __name__ == "__main__":
    unittest.main()
