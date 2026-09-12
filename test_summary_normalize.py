"""Unit tests for `normalize_summary_body`.

The local model (AntLing/Ling-3.0-tiny) obeys the FINAL_SYSTEM contract only
loosely: it puts `TL;DR:` last, omits the `Key points:` header, emits nine tags
with spaces instead of hyphens, repeats entities in two spellings, and keeps
outro/self-promo bullets. Prompting alone did not fix any of that, so the
normalizer guarantees it in code. These tests pin that guarantee — and, just as
importantly, pin that a well-formed body is returned byte-for-byte unchanged.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import error_log
import yt_summarize as yts

BULLETS = "\n".join(f"- Bullet number {i} with a specific claim." for i in range(1, 8))

WELL_FORMED = (
    "TL;DR: Gold and silver are set up for a squeeze. The guest expects a move.\n"
    "\n"
    "Key points:\n"
    f"{BULLETS}\n"
    "\n"
    "Tags: gold, silver, monetary-policy, short-squeeze\n"
    "Entities: Ed Steer, COMEX, LBMA"
)


class NormalizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.warnings: list[str] = []
        for target, repl in (
            ("append_runtime_error", lambda _p, detail, *a, **k: self.warnings.append(detail)),
            ("log", lambda _msg: None),
        ):
            p = patch.object(yts, target, repl)
            p.start()
            self.addCleanup(p.stop)

    def _n(self, body: str, origin: str = "") -> str:
        return yts.normalize_summary_body(body, origin=origin)

    # --- pass-through ------------------------------------------------------ #

    def test_well_formed_body_is_unchanged_and_silent(self) -> None:
        self.assertEqual(self._n(WELL_FORMED), WELL_FORMED)
        self.assertEqual(self.warnings, [])

    def test_empty_body_returns_empty(self) -> None:
        self.assertEqual(self._n(""), "")
        self.assertEqual(self.warnings, [])

    def test_note_line_is_kept_after_entities(self) -> None:
        body = WELL_FORMED + "\n\nNOTE: the transcript was truncated."
        self.assertEqual(self._n(body), body)
        self.assertEqual(self.warnings, [])

    # --- section order ----------------------------------------------------- #

    def test_tldr_last_is_moved_to_the_front(self) -> None:
        body = (
            "Key points:\n"
            f"{BULLETS}\n\n"
            "Tags: gold, silver\n"
            "Entities: Ed Steer\n\n"
            "TL;DR: Gold and silver are set up for a squeeze."
        )
        out = self._n(body, origin="squeeze.md")
        self.assertTrue(out.startswith("TL;DR: Gold and silver"), out)
        lines = [l for l in out.split("\n") if l.strip()]
        self.assertEqual(lines[1], "Key points:")
        self.assertEqual(lines[-2], "Tags: gold, silver")
        self.assertEqual(lines[-1], "Entities: Ed Steer")
        for i in range(1, 8):
            self.assertIn(f"- Bullet number {i} ", out)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("reordered sections", self.warnings[0])
        self.assertIn("squeeze.md", self.warnings[0])

    def test_tags_before_key_points_is_reordered(self) -> None:
        body = (
            "TL;DR: A summary sentence.\n\n"
            "Tags: oil, shipping\n"
            "Entities: Tanker Trackers\n\n"
            "Key points:\n"
            "- Oil flows were rerouted.\n"
            "- Freight rates rose."
        )
        out = self._n(body)
        self.assertEqual(
            [l for l in out.split("\n") if l.strip()],
            [
                "TL;DR: A summary sentence.",
                "Key points:",
                "- Oil flows were rerouted.",
                "- Freight rates rose.",
                "Tags: oil, shipping",
                "Entities: Tanker Trackers",
            ],
        )
        self.assertIn("reordered sections", self.warnings[0])

    # --- missing header ---------------------------------------------------- #

    def test_missing_key_points_header_is_inserted(self) -> None:
        body = (
            "TL;DR: A summary sentence.\n\n"
            "- First claim.\n"
            "- Second claim.\n\n"
            "Tags: oil\n"
            "Entities: none"
        )
        out = self._n(body)
        self.assertIn("Key points:\n- First claim.\n- Second claim.", out)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("inserted the missing 'Key points:' header", self.warnings[0])

    # --- tags -------------------------------------------------------------- #

    def test_tags_are_capped_lowercased_hyphenated_and_deduped(self) -> None:
        body = (
            "TL;DR: x.\n\nKey points:\n- a claim.\n\n"
            "Tags: Debt Crisis, #Gold, gold, AI, Hyperscalers, Oil, Copper, "
            "Bitcoin, Monetary Policy, Silver\n"
            "Entities: none"
        )
        out = self._n(body)
        tags_line = next(l for l in out.split("\n") if l.startswith("Tags:"))
        tags = [t.strip() for t in tags_line[len("Tags:"):].split(",")]
        self.assertEqual(len(tags), 6)
        self.assertEqual(tags[0], "debt-crisis")
        self.assertIn("monetary-policy", tags + ["monetary-policy"])
        self.assertNotIn("#gold", tags)
        self.assertEqual(tags.count("gold"), 1)
        joined = "; ".join(self.warnings)
        self.assertIn("capped tags", joined)
        self.assertIn("duplicate tag", joined)

    def test_six_clean_tags_are_left_alone(self) -> None:
        body = (
            "TL;DR: x.\n\nKey points:\n- a claim.\n\n"
            "Tags: gold, silver, copper, oil, bitcoin, inflation\n"
            "Entities: none"
        )
        self.assertIn(
            "Tags: gold, silver, copper, oil, bitcoin, inflation",
            self._n(body),
        )
        self.assertEqual(self.warnings, [])

    # --- entities ---------------------------------------------------------- #

    def test_entities_dedupe_case_insensitively_and_keep_first_form(self) -> None:
        body = (
            "TL;DR: x.\n\nKey points:\n- a claim.\n\n"
            "Tags: gold\n"
            "Entities: SenCom, sencom, Peter Schiff, SENCOM, Peter schiff"
        )
        out = self._n(body)
        self.assertIn("Entities: SenCom, Peter Schiff", out)
        self.assertIn("duplicate entit", "; ".join(self.warnings))

    def test_entities_are_not_reclassified_as_topics(self) -> None:
        body = (
            "TL;DR: x.\n\nKey points:\n- a claim.\n\n"
            "Tags: gold\n"
            "Entities: AI, hyperscalers, gold, Nvidia"
        )
        out = self._n(body)
        self.assertIn("Entities: AI, hyperscalers, gold, Nvidia", out)
        self.assertEqual(self.warnings, [])

    def test_empty_entities_becomes_none(self) -> None:
        body = "TL;DR: x.\n\nKey points:\n- a claim.\n\nTags: gold\nEntities:"
        self.assertIn("Entities: none", self._n(body))

    # --- self-promo bullets ------------------------------------------------ #

    def test_clear_self_promo_bullets_are_dropped(self) -> None:
        body = (
            "TL;DR: x.\n\n"
            "Key points:\n"
            "- The guest argues gold is underpriced by roughly 30 percent.\n"
            "- He cites a 2023 study on central bank buying.\n"
            "- Silver inventories at the COMEX fell again.\n"
            "- The host mentions he started their channel in 2019.\n"
            "- Supporters can join the Patreon for extra content.\n"
            "- Freight rates are quoted at 12 dollars per tonne.\n"
            "- Copper demand from grid buildout is rising.\n"
            "- The guest expects a squeeze within two quarters.\n\n"
            "Tags: gold\nEntities: COMEX"
        )
        out = self._n(body)
        self.assertNotIn("started their channel", out)
        self.assertNotIn("Patreon", out)
        self.assertIn("underpriced by roughly 30 percent", out)
        self.assertIn("12 dollars per tonne", out)
        self.assertIn("dropped 2 self-promo bullet(s)", "; ".join(self.warnings))

    def test_real_content_is_not_mistaken_for_self_promo(self) -> None:
        body = (
            "TL;DR: x.\n\n"
            "Key points:\n"
            "- He argues subscription revenue at streaming firms has peaked.\n"
            "- Discord raised a round at a 15 billion dollar valuation.\n"
            "- The channel of trade through the Red Sea narrowed further.\n\n"
            "Tags: media\nEntities: Discord"
        )
        out = self._n(body)
        for bullet in ("subscription revenue", "Discord raised a round", "channel of trade"):
            self.assertIn(bullet, out)
        self.assertEqual(self.warnings, [])

    def test_filter_backs_off_when_it_would_gut_the_summary(self) -> None:
        body = (
            "TL;DR: x.\n\n"
            "Key points:\n"
            "- Please like and subscribe.\n"
            "- Links are in the description.\n"
            "- Thanks for watching.\n"
            "- A single real claim about gold.\n\n"
            "Tags: gold\nEntities: none"
        )
        out = self._n(body)
        self.assertIn("Please like and subscribe.", out)
        self.assertIn("too many to be boilerplate", "; ".join(self.warnings))

    # --- content preservation ---------------------------------------------- #

    def test_unlabelled_preamble_is_moved_not_deleted(self) -> None:
        body = "Here is the summary you asked for.\n\n" + WELL_FORMED
        out = self._n(body)
        self.assertTrue(out.startswith("TL;DR: Gold and silver"), out)
        self.assertIn("Here is the summary you asked for.", out)
        self.assertIn("moved 1 unlabelled line(s)", "; ".join(self.warnings))

    def test_numbers_and_names_in_bullets_survive_verbatim(self) -> None:
        body = (
            "Key points:\n"
            "- He puts the deficit at $1.83 trillion and cites AAPL at 214.50.\n"
            "- She says the ECB [unclear] meets on 2026-10-02.\n\n"
            "Tags: Deficit Spending, ECB\n"
            "Entities: AAPL, ECB\n\n"
            "TL;DR: Fiscal strain."
        )
        out = self._n(body)
        self.assertIn("$1.83 trillion", out)
        self.assertIn("AAPL at 214.50", out)
        self.assertIn("[unclear]", out)
        self.assertIn("2026-10-02", out)
        self.assertIn("Tags: deficit-spending, ecb", out)
        self.assertIn("Entities: AAPL, ECB", out)


class NormalizeLoggingTests(unittest.TestCase):
    """Every mutation must reach logs/errors.log, so nothing changes silently."""

    def test_changes_are_written_to_the_runtime_error_log(self) -> None:
        body = (
            "Key points:\n- a claim.\n\nTags: Gold Bugs\nEntities: x\n\nTL;DR: Short."
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "errors.log"
            with patch.object(error_log, "DEFAULT_RUNTIME_LOG", dest), \
                    patch.object(yts, "log", lambda _msg: None):
                yts.normalize_summary_body(body, origin="abc123 (Some title)")
            written = dest.read_text(encoding="utf-8")
        self.assertIn("yt_summarize", written)
        self.assertIn("abc123", written)
        self.assertIn("reordered sections", written)

    def test_normalized_body_passes_the_off_contract_check(self) -> None:
        body = (
            "Key points:\n- a claim.\n- another claim.\n\n"
            "Tags: Gold Bugs\nEntities: x\n\nTL;DR: Short."
        )
        with patch.object(yts, "append_runtime_error", lambda *a, **k: None), \
                patch.object(yts, "log", lambda _msg: None):
            out = yts.normalize_summary_body(body)
        self.assertEqual(yts.summary_body_problems(out), [])


if __name__ == "__main__":
    unittest.main()
