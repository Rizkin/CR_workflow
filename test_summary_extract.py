"""Unit tests for order-insensitive summary-body extraction.

The local summarizer sometimes emits the FINAL_SYSTEM sections out of order
(bullets, Tags, Entities, then `TL;DR:` last). The old extractor anchored on the
TL;DR line and returned everything below it, which silently dropped the bullets.
These tests pin the new contract: strip only the known file header, keep every
body line whatever the order, and log loudly when the body is off-contract.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import brief_core
import error_log
import yt_summarize as yts

HEADER = (
    "\U0001f3ac Ed Steer - A Gold & Silver Short Squeeze - Capital Cosm\n"
    "https://youtu.be/CnhLKf2Bd5U\n"
    "(summary via captions)\n\n"
)

BULLETS = "\n".join(f"- Bullet number {i} with a claim." for i in range(1, 8))

ORDERED_BODY = (
    "TL;DR: Gold and silver are set up for a squeeze. The guest expects a move.\n\n"
    "Key points:\n"
    f"{BULLETS}\n\n"
    "Tags: gold, silver, commodities, squeeze\n"
    "Entities: Ed Steer, COMEX, LBMA"
)

# The order the model actually produced in the verified smoke test.
TLDR_LAST_BODY = (
    "Key points:\n"
    f"{BULLETS}\n\n"
    "Tags: gold, silver, commodities, squeeze\n"
    "Entities: Ed Steer, COMEX, LBMA\n\n"
    "TL;DR: Gold and silver are set up for a squeeze. The guest expects a move."
)


class ExtractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.warnings: list[str] = []
        for target, repl in (
            ("append_runtime_error", lambda _p, detail, *a, **k: self.warnings.append(detail)),
            ("log", lambda _msg: None),
        ):
            p = patch.object(yts, target, repl)
            p.start()
            self.addCleanup(p.stop)

    def test_correctly_ordered_output_is_body_verbatim(self) -> None:
        body = yts.extract_tldr_key_points(HEADER + ORDERED_BODY)
        self.assertEqual(body, ORDERED_BODY)
        self.assertEqual(self.warnings, [])

    def test_header_is_stripped_not_anchored_on_tldr(self) -> None:
        for line in HEADER.strip().split("\n"):
            self.assertNotIn(line, yts.extract_tldr_key_points(HEADER + ORDERED_BODY))

    def test_tldr_last_preserves_bullets_tags_and_entities(self) -> None:
        body = yts.extract_tldr_key_points(HEADER + TLDR_LAST_BODY, origin="smoke.md")
        self.assertEqual(body, TLDR_LAST_BODY)
        for i in range(1, 8):
            self.assertIn(f"- Bullet number {i} ", body)
        self.assertIn("Tags: gold, silver, commodities, squeeze", body)
        self.assertIn("Entities: Ed Steer, COMEX, LBMA", body)
        self.assertIn("TL;DR: Gold and silver", body)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("content above the TL;DR line", self.warnings[0])
        self.assertIn("smoke.md", self.warnings[0])

    def test_missing_tldr_keeps_bullets_and_warns(self) -> None:
        raw = HEADER + "Key points:\n" + BULLETS + "\nTags: a, b\n"
        body = yts.extract_tldr_key_points(raw, origin="no_tldr.md")
        for i in range(1, 8):
            self.assertIn(f"- Bullet number {i} ", body)
        self.assertIn("Tags: a, b", body)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("missing 'TL;DR:'", self.warnings[0])

    def test_missing_key_points_label_warns_but_keeps_text(self) -> None:
        raw = HEADER + "TL;DR: Short one.\n\n" + BULLETS
        body = yts.extract_tldr_key_points(raw, origin="no_kp.md")
        self.assertIn("- Bullet number 7 ", body)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("missing 'Key points:'", self.warnings[0])

    def test_note_line_survives(self) -> None:
        raw = HEADER + ORDERED_BODY + "\n\nNOTE: transcript was partially inaudible."
        body = yts.extract_tldr_key_points(raw)
        self.assertIn("NOTE: transcript was partially inaudible.", body)
        self.assertEqual(self.warnings, [])

    def test_note_line_survives_above_tldr(self) -> None:
        raw = HEADER + "NOTE: transcript truncated.\n\n" + ORDERED_BODY
        body = yts.extract_tldr_key_points(raw, origin="note_first.md")
        self.assertIn("NOTE: transcript truncated.", body)
        self.assertIn("- Bullet number 1 ", body)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("content above the TL;DR line", self.warnings[0])

    def test_bold_section_labels_are_recognised_as_on_contract(self) -> None:
        raw = HEADER + "**TL;DR:** Bold label.\n\n**Key points:**\n" + BULLETS
        self.assertIn("- Bullet number 1 ", yts.extract_tldr_key_points(raw))
        self.assertEqual(self.warnings, [])

    def test_empty_body_returns_empty(self) -> None:
        self.assertEqual(yts.extract_tldr_key_points(HEADER), "")
        self.assertEqual(self.warnings, [])


class RuntimeLogTests(unittest.TestCase):
    """The real `append_runtime_error`, pointed at a temp file."""

    def test_off_contract_body_is_written_to_errors_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "errors.log"
            with patch.object(error_log, "DEFAULT_RUNTIME_LOG", dest), \
                    patch.object(yts, "log", lambda _msg: None):
                yts.extract_tldr_key_points(HEADER + TLDR_LAST_BODY, origin="smoke.md")
            written = dest.read_text(encoding="utf-8")
        self.assertIn("yt_summarize", written)
        self.assertIn("smoke.md", written)
        self.assertIn("content above the TL;DR line", written)


class RealSummaryFileTests(unittest.TestCase):
    """The saved files on disk must parse to exactly `contents minus the header`."""

    def test_existing_well_formed_summaries_parse_to_their_body(self) -> None:
        root = Path(__file__).resolve().parent / "summaries"
        if not root.is_dir():
            self.skipTest("no summaries/ directory")
        files = [p for p in sorted(root.rglob("*.md")) if p.parent != root]
        if not files:
            self.skipTest("no per-video summaries on disk")
        checked = 0
        with patch.object(yts, "append_runtime_error", lambda *a, **k: None), \
                patch.object(yts, "log", lambda _msg: None):
            for path in files:
                raw = path.read_text(encoding="utf-8", errors="replace")
                lines = raw.replace("\r\n", "\n").split("\n")
                if not (lines and lines[0].startswith("\U0001f3ac")):
                    continue
                expected = "\n".join(lines[yts.SUMMARY_HEADER_LINES:]).strip()
                self.assertEqual(
                    yts.extract_tldr_key_points(raw, origin=path.name),
                    expected,
                    f"{path.name} did not parse to its body",
                )
                checked += 1
        self.assertGreater(checked, 0)


class DigestFlowTests(unittest.TestCase):
    def test_misordered_summary_flows_whole_into_digest_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "capitalcosm"
            folder.mkdir(parents=True)
            (folder / "20260910_Gold_squeeze_CnhLKf2Bd5U.md").write_text(
                HEADER + TLDR_LAST_BODY, encoding="utf-8"
            )
            with patch.object(yts, "append_runtime_error", lambda *a, **k: None), \
                    patch.object(yts, "log", lambda _msg: None):
                items = yts.collect_digest_items(
                    root, 2, None, content_day=date(2026, 9, 10), lookback_days=1
                )
            self.assertEqual(len(items), 1)
            notes = yts.format_digest_notes(items)
        for i in range(1, 8):
            self.assertIn(f"- Bullet number {i} ", notes)
        self.assertIn("Tags: gold, silver, commodities, squeeze", notes)
        self.assertIn("Entities: Ed Steer, COMEX, LBMA", notes)
        self.assertIn("TL;DR: Gold and silver", notes)


class BoilerplateTests(unittest.TestCase):
    def test_tags_and_entities_never_become_brief_items(self) -> None:
        section = (
            "The first real paragraph carries a claim about gold supply and a number, "
            "namely a 12 percent move, attributed to the guest.\n\n"
            "The second real paragraph describes the silver market and the guest's "
            "expectation of a squeeze in the coming quarter.\n\n"
            "Tags: gold, silver, commodities, squeeze\n\n"
            "Entities: Ed Steer, COMEX, LBMA"
        )
        items = brief_core.deterministic_segment(section)
        self.assertEqual(len(items), 2)
        joined = "\n".join(items)
        self.assertNotIn("Tags:", joined)
        self.assertNotIn("Entities:", joined)

    def test_bold_tags_and_entities_are_also_filtered(self) -> None:
        section = (
            "A real paragraph about the oil market that runs long enough to look like "
            "a genuine brief item rather than a heading line.\n\n"
            "Another real paragraph about tanker rates and the guest's forecast for "
            "the next two quarters of shipping demand.\n\n"
            "**Tags:** oil, tankers\n\n"
            "**Entities:** Tanker Trackers"
        )
        items = brief_core.deterministic_segment(section)
        joined = "\n".join(items)
        self.assertNotIn("Tags:", joined)
        self.assertNotIn("Entities:", joined)

    def test_real_content_mentioning_tags_is_kept(self) -> None:
        section = (
            "Tags on shipping containers are being used to track sanctioned cargo, "
            "the guest argues, and he cites a 2026 example from the Gulf.\n\n"
            "A second paragraph continues the argument with a specific figure of "
            "roughly 40 vessels affected."
        )
        items = brief_core.deterministic_segment(section)
        self.assertEqual(len(items), 2)
        self.assertIn("Tags on shipping containers", "\n".join(items))


if __name__ == "__main__":
    unittest.main()
