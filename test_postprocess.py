"""Unit tests for validate_summary / repair_summary / provenance (no live LLM)."""

from __future__ import annotations

import unittest

from postprocess import (
    apply_summary_guard,
    extract_normalized_numbers,
    has_repeat_loop,
    normalize_number_token,
    repair_summary,
    validate_summary,
)


SOURCE = (
    "He says core CPI printed 3.2 percent in May. "
    "Jerome Powell said the Federal Reserve will hold. "
    "She cites a 2024 BIS paper. TLT is mentioned."
)


class ValidateTests(unittest.TestCase):
    def test_well_formed_passes(self) -> None:
        text = (
            "TL;DR: A rates talk.\n"
            "Key points:\n"
            "- He says core CPI printed 3.2 percent.\n"
            "Tags: inflation\n"
            "Entities: Federal Reserve"
        )
        ok, problems = validate_summary(text)
        self.assertTrue(ok, problems)

    def test_missing_tldr_fails(self) -> None:
        ok, problems = validate_summary("Key points:\n- x\nTags: a\nEntities: none")
        self.assertFalse(ok)
        self.assertTrue(any("TL;DR" in p for p in problems))


class RepairProvenanceTests(unittest.TestCase):
    def test_drops_bullet_with_invented_number(self) -> None:
        body = (
            "TL;DR: A rates talk.\n"
            "Key points:\n"
            "- He says core CPI printed 3.2 percent.\n"
            "- He claims unemployment printed 9.9 percent.\n"
            "Tags: Inflation, News, Video\n"
            "Entities: Federal Reserve, MadeUpCorp"
        )
        logs: list[str] = []
        out = repair_summary(body, SOURCE, 4, log=logs.append)
        self.assertIn("3.2", out)
        self.assertNotIn("9.9", out)
        self.assertIn("Entities: Federal Reserve", out)
        self.assertNotIn("MadeUpCorp", out)
        tags_line = next(ln for ln in out.splitlines() if ln.startswith("Tags:"))
        self.assertEqual(tags_line, "Tags: inflation")
        self.assertTrue(any("provenance" in m or "9.9" in m for m in logs))

    def test_drops_promo_bullet(self) -> None:
        body = (
            "TL;DR: Talk.\n"
            "Key points:\n"
            "- He says core CPI printed 3.2 percent.\n"
            "- Please subscribe and smash that like button.\n"
            "Tags: inflation\n"
            "Entities: none"
        )
        out = repair_summary(body, SOURCE, 4)
        self.assertNotIn("subscribe", out.lower())
        self.assertIn("3.2", out)

    def test_never_emits_failed_provenance_bullet(self) -> None:
        body = (
            "TL;DR: Talk.\n"
            "Key points:\n"
            "- Fake print of 12.7 percent.\n"
            "Tags: x\n"
            "Entities: none"
        )
        out = repair_summary(body, SOURCE, 4)
        self.assertNotIn("12.7", out)

    def test_normalize_number_strips_junk(self) -> None:
        self.assertEqual(normalize_number_token("3.20%"), "3.2")
        self.assertEqual(normalize_number_token("1,200"), "1200")
        src = extract_normalized_numbers("about $1,200 and 3.20%")
        self.assertIn("1200", src)
        self.assertIn("3.2", src)


class LoopAndGuardTests(unittest.TestCase):
    def test_loop_detector(self) -> None:
        phrase = "alpha bravo charlie delta echo foxtrot golf hotel "
        self.assertTrue(has_repeat_loop((phrase * 4).strip()))
        self.assertFalse(has_repeat_loop("He says core CPI printed 3.2 percent in May."))

    def test_retry_then_repair_note(self) -> None:
        bad = "not a template"
        good_enough = (
            "TL;DR: A rates talk.\n"
            "Key points:\n"
            "- He says core CPI printed 3.2 percent.\n"
            "Tags: inflation\n"
            "Entities: Federal Reserve"
        )
        out = apply_summary_guard(bad, SOURCE, 4, retry_fn=lambda: good_enough)
        ok, _ = validate_summary(out)
        self.assertTrue(ok)
        self.assertNotIn("NOTE: repaired output", out)

    def test_second_failure_adds_repaired_note(self) -> None:
        out = apply_summary_guard("garbage", SOURCE, 4, retry_fn=lambda: "still garbage")
        self.assertIn("NOTE: repaired output", out)
        self.assertTrue(out.startswith("TL;DR:"))


if __name__ == "__main__":
    unittest.main()
