"""SOURCE: / ## digest section headings (code guarantee, not prompt-only)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from docx import Document

import brief_core as bc
import yt_summarize as yts


SOURCE_MD = """# Daily digest 2026-09-11

TL;DR: Yields rose and the Fed is trapped.

SOURCE: CapitalCosm
- The 10-year yield is 4.92%.

**SOURCE:** Forward Guidance
- The bond market is selling off.

**SOURCE: X desk**
- Traders flagged a buyback.
"""

H2_MD = """# Daily digest 2026-09-11

TL;DR: Yields rose and the Fed is trapped.

## CapitalCosm
- The 10-year yield is 4.92%.

## Forward Guidance
- The bond market is selling off.
"""

MIXED_MD = """# Daily digest 2026-09-11

TL;DR: Mixed headings still parse.

## The Duran
- Putin spoke to Trump.

SOURCE: CapitalCosm
- Debt-to-GDP is 130%.

**SOURCE:** X desk
- A quote tweet named the 10-year.
"""


class NormalizeDigestHeadingsTests(unittest.TestCase):
    def test_source_lines_become_h2(self) -> None:
        out = yts.normalize_digest_source_headings(SOURCE_MD)
        self.assertIn("## CapitalCosm", out)
        self.assertIn("## Forward Guidance", out)
        self.assertIn("## X desk", out)
        self.assertNotIn("SOURCE: CapitalCosm", out)
        self.assertNotIn("**SOURCE:**", out)

    def test_existing_h2_kept(self) -> None:
        out = yts.normalize_digest_source_headings(H2_MD)
        self.assertEqual(out, H2_MD)
        self.assertEqual(out.count("## CapitalCosm"), 1)
        self.assertEqual(out.count("## Forward Guidance"), 1)

    def test_mixed_keeps_h2_and_converts_source(self) -> None:
        out = yts.normalize_digest_source_headings(MIXED_MD)
        self.assertIn("## The Duran", out)
        self.assertIn("## CapitalCosm", out)
        self.assertIn("## X desk", out)
        self.assertNotIn("SOURCE: CapitalCosm", out)

    def test_does_not_invent_sources(self) -> None:
        raw = "# Daily digest 2026-09-11\n\nTL;DR: Nothing else.\n\n- A lone bullet.\n"
        out = yts.normalize_digest_source_headings(raw)
        self.assertEqual(out, raw)
        self.assertNotIn("\n## ", "\n" + out)


class ParseDigestMarkdownTests(unittest.TestCase):
    def _names(self, text: str) -> list[str]:
        parsed = yts._parse_digest_markdown(text, "digest_20260911.md")
        return [c["name"] for c in parsed["channels"]]

    def test_source_lines_become_sections(self) -> None:
        self.assertEqual(
            self._names(SOURCE_MD),
            ["CapitalCosm", "Forward Guidance", "X desk"],
        )

    def test_h2_headings_still_work(self) -> None:
        self.assertEqual(self._names(H2_MD), ["CapitalCosm", "Forward Guidance"])

    def test_mixed_source_and_h2(self) -> None:
        self.assertEqual(
            self._names(MIXED_MD),
            ["The Duran", "CapitalCosm", "X desk"],
        )

    def test_empty_source_label_is_not_a_section(self) -> None:
        raw = "# Daily digest 2026-09-11\n\nTL;DR: x.\n\nSOURCE:\n- leftover.\n"
        self.assertEqual(self._names(raw), [])


class ParseDigestDocxTests(unittest.TestCase):
    def _write(self, path: Path, paragraphs: list[tuple[str | None, str]]) -> None:
        doc = Document()
        for style, text in paragraphs:
            if style == "h1":
                doc.add_heading(text, level=1)
            elif style == "h2":
                doc.add_heading(text, level=2)
            else:
                doc.add_paragraph(text)
        doc.save(str(path))

    def _parse(self, paragraphs: list[tuple[str | None, str]]) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "digest_20260911.docx"
            self._write(path, paragraphs)
            parsed = bc.parse_digest_docx(path)
            return [s.name for s in parsed.sections]

    def test_source_paragraphs_become_sections(self) -> None:
        names = self._parse(
            [
                ("h1", "Daily digest 2026-09-11"),
                (None, "TL;DR: Yields rose."),
                (None, "SOURCE: CapitalCosm"),
                (None, "- The 10-year is 4.92%."),
                (None, "**SOURCE:** Forward Guidance"),
                (None, "- Bonds sold off."),
            ]
        )
        self.assertEqual(names, ["CapitalCosm", "Forward Guidance"])

    def test_h2_headings_still_work(self) -> None:
        names = self._parse(
            [
                ("h1", "Daily digest 2026-09-11"),
                (None, "TL;DR: Yields rose."),
                ("h2", "CapitalCosm"),
                (None, "- The 10-year is 4.92%."),
                ("h2", "X desk"),
                (None, "- A quote tweet."),
            ]
        )
        self.assertEqual(names, ["CapitalCosm", "X desk"])

    def test_mixed_h2_and_source(self) -> None:
        names = self._parse(
            [
                ("h1", "Daily digest 2026-09-11"),
                (None, "TL;DR: Mixed."),
                ("h2", "The Duran"),
                (None, "- Putin spoke."),
                (None, "SOURCE: CapitalCosm"),
                (None, "- Debt-to-GDP is 130%."),
            ]
        )
        self.assertEqual(names, ["The Duran", "CapitalCosm"])

    def test_source_section_name_helper(self) -> None:
        self.assertEqual(bc.source_section_name("SOURCE: CapitalCosm"), "CapitalCosm")
        self.assertEqual(bc.source_section_name("**SOURCE:** X desk"), "X desk")
        self.assertEqual(bc.source_section_name("**SOURCE: Foo**"), "Foo")
        self.assertIsNone(bc.source_section_name("## CapitalCosm"))
        self.assertIsNone(bc.source_section_name("TITLE: A video"))
        self.assertIsNone(bc.source_section_name("SOURCE:"))


if __name__ == "__main__":
    unittest.main()
