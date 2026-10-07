"""Analyst brief Word output and send-path filename (no live Telegram/WhatsApp)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document

import brief_core as bc
import yt_summarize as yts

BRIEF_MD = """---
title: "Analyst Brief — 2026-09-14"
date: 2026-09-14
type: daily-brief
tags: [daily-brief, markets]
sources: ["CapitalCosm"]
---

# Analyst Brief — 2026-09-14

## Bottom line up front
- The 10-year yield is 4.92% as investors sell bonds.

## Markets
### 10-year yield hits 4.92%
- The 10-year Treasury yield rose to 4.92%.
**So what:** He says refinancing gets harder.
#markets #region/us #asset/rates-fi #conviction/med #src/capitalcosm

## Watch ahead / catalysts
- PPI print this week
"""


def _all_docx_text(path: Path) -> str:
    doc = Document(str(path))
    bits = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                bits.extend(p.text for p in cell.paragraphs)
    return "\n".join(bits)


class WriteBriefDocxTests(unittest.TestCase):
    def test_artifacts_write_docx_and_keep_md(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "analyst-brief-2026-09-14.md"
            out = bc.write_brief_artifacts(BRIEF_MD, dest)
            self.assertEqual(out.name, "analyst-brief-2026-09-14.docx")
            self.assertTrue(out.is_file())
            self.assertTrue(out.with_suffix(".md").is_file())
            self.assertIn("10-year yield is 4.92%", out.with_suffix(".md").read_text(encoding="utf-8"))
            blob = _all_docx_text(out)
            self.assertIn("ANALYST BRIEF", blob)
            self.assertIn("BOTTOM LINE UP FRONT", blob)
            self.assertIn("The 10-year yield is 4.92%", blob)
            self.assertIn("Markets", blob)
            self.assertIn("PPI print this week", blob)
            self.assertGreater(out.stat().st_size, 1000)

    def test_write_brief_docx_direct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "analyst-brief-2026-09-14.docx"
            got = yts.write_brief_docx(BRIEF_MD, path)
            self.assertEqual(got, path)
            self.assertTrue(path.is_file())
            self.assertIn("10-year yield hits 4.92%", _all_docx_text(path))


class TelegramSendPathTests(unittest.TestCase):
    def test_send_document_uses_docx_filename_and_mime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "analyst-brief-2026-09-14.docx"
            path.write_bytes(b"PK\x03\x04fake-docx")
            captured: dict = {}

            class _Resp:
                status_code = 200
                ok = True
                text = '{"ok":true}'

                def json(self) -> dict:
                    return {"ok": True}

            def fake_post(url, **kwargs):
                captured["url"] = url
                captured["files"] = kwargs.get("files")
                captured["data"] = kwargs.get("data")
                return _Resp()

            with patch.object(yts, "TELEGRAM_BOT_TOKEN", "tok"):
                with patch.object(yts, "TELEGRAM_CHAT_ID", "123"):
                    with patch.object(yts.requests, "post", side_effect=fake_post):
                        sent = yts.send_telegram_document(path, "Analyst brief 2026-09-14")
            self.assertTrue(sent)
            self.assertIn("sendDocument", captured["url"])
            name, _fh, mime = captured["files"]["document"]
            self.assertEqual(name, "analyst-brief-2026-09-14.docx")
            self.assertEqual(
                mime,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            self.assertEqual(captured["data"]["caption"], "Analyst brief 2026-09-14")


if __name__ == "__main__":
    unittest.main()
