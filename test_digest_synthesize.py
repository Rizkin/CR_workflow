"""Digest synthesize/normalize must keep every source and refuse a cut file."""

from __future__ import annotations

import tempfile
import unittest
from argparse import Namespace
from datetime import date
from pathlib import Path
from unittest.mock import patch

import yt_summarize as yts
from token_usage import ist_content_window

CONTENT_DAY = date(2026, 9, 11)
HEADER = (
    "\U0001f3ac {title} - {author}\n"
    "https://youtu.be/{vid}\n"
    "(summary via captions)\n\n"
)

TRUNCATED_DIGEST = """# Daily digest 2026-09-11

TL;DR: Yields rose and the Fed is trapped.

## CapitalCosm
- Debt-to-GDP is 130%.

## Forward Guidance
- He notes the bond market is selling off due to a $6 billion buyback announcement and
"""


def _item(channel: str, title: str, vid: str, body: str) -> dict:
    return {
        "channel": channel,
        "title": title,
        "video_id": vid,
        "url": f"https://youtu.be/{vid}" if vid != "tweets" else "",
        "body": body,
        "dt": None,
        "path": None,
    }


def _write_video(folder: Path, author: str, title: str, vid: str, body: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    slug = title.replace(" ", "_")[:40]
    path = folder / f"20260911_{slug}_{vid}.md"
    path.write_text(
        HEADER.format(title=title, author=author, vid=vid) + body,
        encoding="utf-8",
    )
    return path


def _args(save_dir: Path) -> Namespace:
    start, end = ist_content_window(CONTENT_DAY, 1)
    return Namespace(
        url=None,
        channels=None,
        days=1,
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
        digest=True,
        digest_docx=None,
        no_auto_digest=True,
    )


CAPITAL_BODY = (
    "TL;DR: Yields hit 4.92% on the 10-year.\n\n"
    "Key points:\n"
    "- The US debt-to-GDP ratio has surged to 130%.\n"
    "Tags: bonds\n"
    "Entities: Fed\n"
)
FG_BODY = (
    "TL;DR: The Fed will hold rates through Q3.\n\n"
    "Key points:\n"
    "- He notes the bond market is selling off due to a $6 billion buyback announcement "
    "and a hot PPI print.\n"
)
DURAN_BODY = (
    "TL;DR: Trump shifted toward a harder Ukraine line.\n\n"
    "Key points:\n"
    "- Ratcliffe could not meet Russian officials.\n"
)
SHIP_BODY = (
    "TL;DR: Hundreds of boats evacuated lower Manhattan.\n\n"
    "Key points:\n"
    "- A Coast Guard radio call mobilized the fleet.\n"
)
X_BODY = (
    "TL;DR: Desks flag a 3.4% CPI print.\n\n"
    "Key points:\n"
    "- @KobeissiLetter cites August CPI inflation coming in at 3.4%.\n"
)


class AssembleDigestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.items = [
            _item("CapitalCosm", "Bond implosion", "aaaaaaaaaaa", CAPITAL_BODY),
            _item("Forward Guidance", "Fed trap", "bbbbbbbbbbb", FG_BODY),
            _item("The Duran", "Ukraine", "ccccccccccc", DURAN_BODY),
            _item("What's Going on With Shipping?", "Boatlift", "ddddddddddd", SHIP_BODY),
            _item("X desk", "X desk", "tweets", X_BODY),
        ]

    def test_assemble_keeps_every_source_and_drops_tags(self) -> None:
        text = yts.assemble_digest_sections(self.items)
        for name in yts.digest_source_names(self.items):
            self.assertIn(f"## {name}", text)
        self.assertIn("aaaaaaaaaaa", text)
        self.assertIn("debt-to-GDP ratio has surged to 130%", text)
        self.assertIn("$6 billion buyback announcement", text)
        self.assertIn("Ratcliffe could not meet", text)
        self.assertIn("Coast Guard radio call", text)
        self.assertIn("August CPI inflation coming in at 3.4%", text)
        self.assertNotIn("Tags:", text)
        self.assertNotIn("Entities:", text)

    def test_normalize_does_not_drop_sources(self) -> None:
        raw = (
            "TL;DR: Themes.\n\n"
            "SOURCE: CapitalCosm\n- Yields rose.\n\n"
            "**SOURCE:** X desk\n- CPI printed 3.4%.\n"
        )
        out = yts.normalize_digest_source_headings(raw)
        self.assertIn("## CapitalCosm", out)
        self.assertIn("## X desk", out)
        self.assertIn("Yields rose.", out)
        self.assertIn("CPI printed 3.4%.", out)

    def test_synthesize_keeps_sources_when_llm_returns_a_partial_rewrite(self) -> None:
        def fake_chat(*_a, **_k) -> str:
            return (
                "TL;DR: Yields rose.\n\n"
                "## CapitalCosm\n- Only the first source.\n"
            )

        with patch.object(yts, "chat", fake_chat), \
                patch.object(yts, "log", lambda _msg: None):
            body = yts.synthesize_digest(self.items, "test-model")
        names = yts.digest_heading_names(body)
        self.assertEqual(
            names,
            [
                "CapitalCosm",
                "Forward Guidance",
                "The Duran",
                "What's Going on With Shipping?",
                "X desk",
            ],
        )
        self.assertIn("Ratcliffe could not meet", body)
        self.assertIn("August CPI inflation coming in at 3.4%", body)

    def test_synthesize_falls_back_when_tldr_is_truncated(self) -> None:
        with patch.object(yts, "chat", lambda *_a, **_k: "TL;DR: Yields rose and"), \
                patch.object(yts, "log", lambda _msg: None):
            body = yts.synthesize_digest(self.items, "test-model")
        self.assertTrue(body.startswith("TL;DR:"))
        self.assertNotIn("Yields rose and\n", body)
        self.assertIn("## X desk", body)
        self.assertIn("4.92%", body)


class AssertDigestCompleteTests(unittest.TestCase):
    def test_real_truncated_digest_fails(self) -> None:
        items = [
            _item("CapitalCosm", "Bond implosion", "aaaaaaaaaaa", CAPITAL_BODY),
            _item("Forward Guidance", "Fed trap", "bbbbbbbbbbb", FG_BODY),
            _item("The Duran", "Ukraine", "ccccccccccc", DURAN_BODY),
            _item("X desk", "X desk", "tweets", X_BODY),
        ]
        with self.assertRaises(yts.SummarizerError) as ctx:
            yts.assert_digest_complete(TRUNCATED_DIGEST, items)
        msg = str(ctx.exception).lower()
        self.assertTrue("incomplete" in msg or "truncated" in msg)
        self.assertTrue(
            "the duran" in msg or "x desk" in msg or "truncated" in msg
        )

    def test_looks_truncated_catches_mid_and(self) -> None:
        self.assertTrue(
            yts.digest_text_looks_truncated(
                "- He notes the bond market is selling off due to a $6 billion "
                "buyback announcement and"
            )
        )
        self.assertFalse(
            yts.digest_text_looks_truncated("- The Fed will hold rates through Q3.")
        )

    def test_complete_stitched_digest_passes(self) -> None:
        items = [
            _item("CapitalCosm", "Bond implosion", "aaaaaaaaaaa", CAPITAL_BODY),
            _item("X desk", "X desk", "tweets", X_BODY),
        ]
        body = "TL;DR: Yields rose.\n\n" + yts.assemble_digest_sections(items)
        yts.assert_digest_complete(body, items)


class BuildDigestWriteGuardTests(unittest.TestCase):
    def test_truncated_output_is_not_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_video(root / "capitalcosm", "CapitalCosm", "Bond implosion", "aaaaaaaaaaa", CAPITAL_BODY)
            _write_video(
                root / "ForwardGuidanceBW",
                "Forward Guidance",
                "Fed trap",
                "bbbbbbbbbbb",
                FG_BODY,
            )
            xdesk = root / "X desk"
            xdesk.mkdir()
            (xdesk / "20260911_tweets.md").write_text(
                "(summary via twitterapi.io)\n\n" + X_BODY,
                encoding="utf-8",
            )
            args = _args(root)
            with patch.object(yts, "synthesize_digest", return_value=TRUNCATED_DIGEST), \
                    patch.object(yts, "log", lambda _msg: None):
                with self.assertRaises(yts.SummarizerError):
                    yts.build_and_deliver_digest(args, channel_urls=None)
            self.assertFalse((root / "digest_20260911.md").exists())
            self.assertFalse((root / "digest_20260911.docx").exists())

    def test_successful_stitch_writes_every_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_video(root / "capitalcosm", "CapitalCosm", "Bond implosion", "aaaaaaaaaaa", CAPITAL_BODY)
            _write_video(
                root / "TheDuran", "The Duran", "Ukraine", "ccccccccccc", DURAN_BODY
            )
            xdesk = root / "X desk"
            xdesk.mkdir()
            (xdesk / "20260911_tweets.md").write_text(
                "(summary via twitterapi.io)\n\n" + X_BODY,
                encoding="utf-8",
            )
            args = _args(root)
            with patch.object(yts, "chat", lambda *_a, **_k: "TL;DR: Yields rose and CPI printed."), \
                    patch.object(yts, "log", lambda _msg: None), \
                    patch.object(yts, "write_digest_docx", lambda *a, **k: a[1]):
                result = yts.build_and_deliver_digest(args, channel_urls=None)
            self.assertIsNotNone(result)
            md_path, _docx = result
            text = md_path.read_text(encoding="utf-8")
            self.assertIn("## CapitalCosm", text)
            self.assertIn("## The Duran", text)
            self.assertIn("## X desk", text)
            self.assertIn("Ratcliffe could not meet", text)


if __name__ == "__main__":
    unittest.main()
