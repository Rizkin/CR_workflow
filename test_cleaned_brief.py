"""Cleaned brief: prompt file, name grounding, slide styling, Forge skip. No network."""

from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from pptx import Presentation

import cleaned_brief as cb

# 1×1 PNG
_MINI_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _digest(path: Path) -> None:
    doc = Document()
    doc.add_heading("Daily Digest", level=1)
    doc.add_paragraph("TL;DR: Red Sea traffic is the day's main risk.")
    doc.add_heading("CapitalCosm", level=2)
    doc.add_paragraph(
        "Alasdair Macleod said bond yields and food prices are the constraint on trade."
    )
    doc.save(str(path))


class PromptAndNormalizeTests(unittest.TestCase):
    def test_prompt_file_keeps_the_brief_rules_without_a_firm_name(self) -> None:
        text = cb.load_prompt()
        self.assertIn("Bottom Line Up Front", text)
        self.assertIn("#051C2C", text)
        self.assertIn("shaded_phrases", text)
        self.assertNotIn("McKinsey", text)
        self.assertNotIn("mckinsey", text.lower())

    def test_normalize_drops_ungrounded_names_and_keeps_shaded_ranges(self) -> None:
        corpus = (
            "CapitalCosm Alasdair Macleod said bond yields and food prices "
            "are the constraint on trade."
        )
        deck = cb.normalize_deck(
            {
                "governing_thought": "Jerome Powell signals a cut.",
                "items": [
                    {
                        "action_title": "Jerome Powell signals a cut.",
                        "bluf": "The Federal Reserve is about to ease.",
                        "so_what": ["Cuts arrive next month."],
                        "source": "CapitalCosm",
                    },
                    {
                        "action_title": "Food prices are the binding constraint on trade.",
                        "bluf": "Alasdair Macleod treats food prices as the binding constraint.",
                        "key_facts": ["Bond yields and food prices are both in the talk."],
                        "drivers": ["Food prices limit trade."],
                        "so_what": ["A +$6-10/bbl path is the stress case."],
                        "accent_phrase": "+$6-10/bbl",
                        "shaded_phrases": ["+$6-10/bbl", "~20-30% chance"],
                        "confidence": "Confidence is moderate if food prices stay high.",
                        "watch": ["Food prices over the next 45 days."],
                        "source": "CapitalCosm",
                    },
                ],
            },
            corpus,
        )
        self.assertEqual(len(deck["items"]), 1)
        item = deck["items"][0]
        self.assertNotIn("Powell", item["action_title"])
        self.assertEqual(item["accent_phrase"], "+$6-10/bbl")
        self.assertIn("+$6-10/bbl", item["shaded_phrases"])
        self.assertNotIn("~20-30% chance", item["shaded_phrases"])
        self.assertEqual(deck["governing_thought"], item["action_title"])

    def test_normalize_empty_items_returns_empty_not_raise(self) -> None:
        deck = cb.normalize_deck({"items": []}, "corpus")
        self.assertEqual(deck["items"], [])

    def test_auto_accent_picks_first_number_when_accent_missing(self) -> None:
        corpus = "CapitalCosm food prices bond yields"
        deck = cb.normalize_deck(
            {
                "items": [
                    {
                        "action_title": "Food prices constrain trade.",
                        "bluf": "Food prices are the binding constraint.",
                        "so_what": ["A +$6-10/bbl path is the stress case."],
                        "source": "CapitalCosm",
                    }
                ]
            },
            corpus,
        )
        self.assertEqual(deck["items"][0]["accent_phrase"], "+$6-10/bbl")


class RenderTests(unittest.TestCase):
    def test_slides_use_navy_fills_accent_rail_and_shade(self) -> None:
        deck = {
            "governing_thought": "Food prices constrain trade through the Red Sea.",
            "items": [
                {
                    "action_title": "Food prices constrain trade through the Red Sea.",
                    "bluf": "Alasdair Macleod treats food prices as the binding constraint.",
                    "key_facts": ["Bond yields and food prices are both in the talk."],
                    "drivers": ["Food prices limit trade."],
                    "so_what": ["A +$6-10/bbl path is the stress case, a ~20-30% chance."],
                    "accent_phrase": "+$6-10/bbl",
                    "shaded_phrases": ["+$6-10/bbl", "~20-30% chance"],
                    "confidence": "Confidence is moderate if food prices stay high.",
                    "watch": ["Food prices over the next 45 days."],
                    "source": "CapitalCosm",
                    "image_bytes": None,
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cleaned-2026-10-09.pptx"
            cb.render_pptx(deck, "2026-10-09", path)
            prs = Presentation(str(path))
            self.assertEqual(len(prs.slides), 2)
            item = prs.slides[1]._element.xml
            self.assertGreaterEqual(item.lower().count("00a3e0"), 1)
            self.assertIn("051c2c", item.lower())
            self.assertIn("ccecf7", item.lower())
            self.assertIn("Georgia", item)
            self.assertIn("Calibri", item)
            self.assertIn(cb.SHADE, item)
            text = "\n".join(
                shape.text_frame.text for shape in prs.slides[1].shapes if shape.has_text_frame
            )
            self.assertIn("So what", text)
            self.assertIn("Source: CapitalCosm", text)
            self.assertIn("+$6-10/bbl", text)
            self.assertNotIn("McKinsey", text)

    def test_render_with_image_bytes_still_writes(self) -> None:
        deck = {
            "governing_thought": "Food prices constrain trade.",
            "items": [
                {
                    "action_title": "Food prices constrain trade.",
                    "bluf": "Food prices are the binding constraint.",
                    "key_facts": ["Bond yields matter."],
                    "drivers": ["Food prices limit trade."],
                    "so_what": ["Watch food prices."],
                    "accent_phrase": "",
                    "shaded_phrases": [],
                    "confidence": "",
                    "watch": [],
                    "source": "CapitalCosm",
                    "image_bytes": _MINI_PNG,
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cleaned-2026-10-09.pptx"
            cb.render_pptx(deck, "2026-10-09", path)
            self.assertTrue(path.is_file())
            prs = Presentation(str(path))
            pics = [s for s in prs.slides[1].shapes if s.shape_type is not None and s.shape_type == 13]
            self.assertGreaterEqual(len(pics), 1)

    def test_digest_keeps_every_video_and_does_not_call_the_model(self) -> None:
        captured: dict = {}

        def fake_chat(system, user, **kwargs):
            captured["system"] = system
            captured["user"] = user
            captured["kwargs"] = kwargs
            return """{
              "governing_thought": "Food prices constrain trade through the Red Sea.",
              "items": [{
                "action_title": "Food prices constrain trade through the Red Sea.",
                "bluf": "Alasdair Macleod treats food prices as the binding constraint.",
                "key_facts": ["Bond yields and food prices are both in the talk."],
                "drivers": ["Food prices limit trade."],
                "so_what": ["A +$6-10/bbl path is the stress case, a ~20-30% chance."],
                "accent_phrase": "+$6-10/bbl",
                "shaded_phrases": ["+$6-10/bbl", "~20-30% chance"],
                "confidence": "Confidence is moderate if food prices stay high.",
                "watch": ["Food prices over the next 45 days."],
                "source": "CapitalCosm"
              }]
            }"""

        with tempfile.TemporaryDirectory() as tmp:
            digest = Path(tmp) / "digest_20261009.docx"
            _digest(digest)
            chat = unittest.mock.Mock(side_effect=fake_chat)
            with patch.object(cb, "openrouter_chat", chat):
                with patch.object(cb, "forge_image", return_value=None):
                    out = cb.run_cleaned_brief(digest, with_images=True)
            self.assertEqual(chat.call_count, 0)
            self.assertEqual(out.name, "cleaned-2026-10-09.pptx")
            prs = Presentation(str(out))
            text = "\n".join(
                shape.text_frame.text for slide in prs.slides for shape in slide.shapes if shape.has_text_frame
            )
            self.assertIn("Alasdair Macleod", text)
            self.assertIn("bond yields and food prices", text)

    def test_two_videos_in_one_channel_both_survive(self) -> None:
        raw = (
            "First story title\n\n"
            "TL;DR: Alpha is the first judgment.\n\n"
            "Key points:\n\n"
            "Alpha fact one stays in full.\n\n"
            "Second story title\n\n"
            "TL;DR: Beta is the second judgment.\n\n"
            "Key points:\n\n"
            "Beta fact one stays in full.\n"
        )
        videos = cb.videos_from_section("Mario Nawfal", raw)
        self.assertEqual([v["action_title"] for v in videos], ["First story title", "Second story title"])
        self.assertIn("Alpha fact one stays in full.", videos[0]["key_facts"])
        self.assertIn("Beta fact one stays in full.", videos[1]["key_facts"])

    def test_run_falls_back_to_digest_sections_when_model_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            digest = Path(tmp) / "digest_20261009.docx"
            _digest(digest)
            with patch.object(cb, "openrouter_chat", side_effect=cb.LlmError("down")):
                with patch.object(cb, "forge_image", return_value=None):
                    out = cb.run_cleaned_brief(digest)
            self.assertTrue(out.is_file())
            prs = Presentation(str(out))
            self.assertGreaterEqual(len(prs.slides), 2)
            text = "\n".join(
                shape.text_frame.text for shape in prs.slides[1].shapes if shape.has_text_frame
            )
            self.assertIn("CapitalCosm", text)


class ForgeClientTests(unittest.TestCase):
    def test_forge_image_returns_none_when_unreachable(self) -> None:
        import forge_client as fc

        with patch.object(fc, "forge_probe", return_value="down"):
            self.assertIsNone(fc.forge_image("Food prices constrain trade."))

    def test_ensure_forge_running_warns_when_bat_missing(self) -> None:
        import forge_client as fc

        with patch.object(fc, "forge_probe", return_value="down"):
            with patch.object(fc, "FORGE_BAT", r"D:\missing\webui-user.bat"):
                status = fc.ensure_forge_running()
        self.assertIn("unavailable", status.lower())

    def test_api_disabled_does_not_start_a_second_forge(self) -> None:
        import forge_client as fc

        with patch.object(fc, "forge_probe", return_value="api-disabled"):
            with patch.object(fc, "_start_forge_process") as start:
                status = fc.ensure_forge_running(unload=False)
        start.assert_not_called()
        self.assertIn("--api", status)
        self.assertIn("unavailable", status.lower())

    def test_image_step_leaves_checkpoint_loaded(self) -> None:
        import forge_client as fc

        with patch.object(fc, "forge_probe", return_value="ok"):
            with patch.object(fc, "unload_checkpoint") as unload:
                status = fc.ensure_forge_running(unload=False)
        unload.assert_not_called()
        self.assertIn("Forge up", status)

    def test_starts_bat_once_when_port_is_closed(self) -> None:
        import forge_client as fc

        seen = {"n": 0}

        def probe(*_a, **_k) -> str:
            seen["n"] += 1
            return "ok" if seen["n"] > 1 else "down"

        with patch.object(fc, "forge_probe", side_effect=probe):
            with patch.object(fc, "_start_forge_process", return_value=None) as start:
                with patch.object(fc, "unload_checkpoint") as unload:
                    status = fc.ensure_forge_running(unload=False)
        start.assert_called_once()
        unload.assert_not_called()
        self.assertIn("Forge started", status)


class AttachImagesTests(unittest.TestCase):
    def test_attach_images_starts_forge_without_unloading(self) -> None:
        deck = {"items": [{"action_title": "One"}, {"action_title": "Two"}]}
        with patch.object(cb, "ensure_forge_running", return_value="Forge started at http://127.0.0.1:7860") as ensure:
            with patch.object(cb, "forge_image", return_value=b"png") as img:
                cb._attach_images(deck)
        ensure.assert_called_once_with(unload=False)
        self.assertEqual(img.call_count, 2)
        self.assertEqual(deck["items"][0]["image_bytes"], b"png")

    def test_attach_images_skips_when_forge_stays_down(self) -> None:
        deck = {"items": [{"action_title": "One"}, {"action_title": "Two"}]}
        with patch.object(cb, "ensure_forge_running", return_value="Forge unavailable (missing bat); slides will ship without images"):
            with patch.object(cb, "forge_image") as img:
                cb._attach_images(deck)
        img.assert_not_called()
        self.assertIsNone(deck["items"][0].get("image_bytes"))


if __name__ == "__main__":
    unittest.main()
