"""Unit tests for SponsorBlock + regex ad filter (mocked HTTP)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import transcript_filter as tf


class _Resp:
    def __init__(self, payload, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status
        self.ok = 200 <= status < 300

    def json(self):
        return self._payload


class SponsorBlockTests(unittest.TestCase):
    def setUp(self) -> None:
        tf._segment_cache.clear()

    def test_404_is_no_segments(self) -> None:
        with patch.object(tf.requests, "get", return_value=_Resp({}, status=404)):
            segs = tf.fetch_sponsor_segments("abcdefghijk")
        self.assertEqual(segs, [])

    def test_timeout_never_raises(self) -> None:
        with patch.object(tf.requests, "get", side_effect=tf.requests.Timeout("nope")):
            segs = tf.fetch_sponsor_segments("abcdefghijk")
        self.assertEqual(segs, [])

    def test_strip_segments_by_midpoint(self) -> None:
        cues = [
            {"text": "intro", "start": 0.0, "duration": 2.0},
            {"text": "ad read", "start": 10.0, "duration": 4.0},
            {"text": "talk", "start": 20.0, "duration": 2.0},
        ]
        kept = tf.strip_segments(cues, [(10.0, 15.0)])
        texts = [c["text"] for c in kept]
        self.assertEqual(texts, ["intro", "talk"])


class RegexFallbackTests(unittest.TestCase):
    def test_sentence_window_deletes_promo(self) -> None:
        text = (
            "Payrolls rose. This episode is brought to you by NordVPN. "
            "Use code SAVE20 today. Smash that like button. Back to the data. "
            "He expects a hold."
        )
        out = tf.strip_promo_regex(text)
        self.assertNotIn("NordVPN", out)
        self.assertIn("Payrolls rose.", out)
        self.assertIn("He expects a hold.", out)

    def test_filter_logs_zero_when_no_segments(self) -> None:
        logs: list[str] = []
        with patch.object(tf, "_log", logs.append):
            with patch.object(tf, "fetch_sponsor_segments", return_value=[]):
                out = tf.filter_transcript("He argues a hold.", video_id="abcdefghijk")
        self.assertEqual(out, "He argues a hold.")
        self.assertTrue(any("removed 0.0s" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
