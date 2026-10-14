"""Cleaned brief: prompt file, name grounding, slide styling, Forge skip. No network."""

from __future__ import annotations

import base64
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.shared import Inches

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


def _docx_dump(path: Path) -> tuple[str, str]:
    doc = Document(str(path))
    chunks = [p.text for p in doc.paragraphs]
    xml_parts = []
    for table in doc.tables:
        xml_parts.append(table._tbl.xml)
        for row in table.rows:
            for cell in row.cells:
                chunks.append(cell.text)
    footer = "\n".join(p.text for s in doc.sections for p in s.footer.paragraphs)
    return "\n".join(chunks + [footer]), "\n".join(xml_parts)


class RenderTests(unittest.TestCase):
    def test_cards_flow_one_row_per_line_and_stories_break_cleanly(self) -> None:
        # Word will not split one tall row with keep-with-next labels; that left banners
        # alone on a page. Each card line is its own row, and stories use page-break-before.
        item = {
            "action_title": "Title",
            "bluf": "Bluf.",
            "key_facts": ["One.", "Two.", "Three."],
            "drivers": [],
            "so_what": ["Why it matters.", "Second point."],
            "source": "Src",
            "image_bytes": None,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cleaned.docx"
            cb.render_docx({"governing_thought": "T", "items": [item, dict(item)]}, "2026-10-10", path)
            doc = Document(str(path))
        facts = [t for t in doc.tables if "KEY FACTS" in t.cell(0, 0).text]
        self.assertEqual(len(facts), 2)
        self.assertEqual(len(facts[0].rows), 4)  # label + 3 bullets
        so = [t for t in doc.tables if "SO WHAT" in t.cell(0, 0).text]
        self.assertEqual(len(so[0].rows), 3)
        self.assertTrue(so[0].rows[-1].cells[0].paragraphs[0].paragraph_format.keep_with_next)
        breaks = [p for p in doc.paragraphs if p.paragraph_format.page_break_before]
        self.assertEqual(len(breaks), 2)
        self.assertNotIn('w:type="page"', doc.element.xml)

    def test_docx_uses_navy_fills_accent_rail_and_shade(self) -> None:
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
            path = Path(tmp) / "cleaned-2026-10-09.docx"
            cb.render_docx(deck, "2026-10-09", path)
            text, xml = _docx_dump(path)
            lowered = xml.lower()
            self.assertGreaterEqual(lowered.count("00a3e0"), 1)
            self.assertIn("051c2c", lowered)
            self.assertIn(cb.SO_WHAT_HEX.lower(), lowered)
            self.assertIn(cb.INK.lower(), lowered)
            self.assertIn(cb.CARD.lower(), lowered)
            doc = Document(str(path))
            self.assertLessEqual(doc.sections[0].page_width, Inches(6))
            self.assertIn("keeplines", lowered)
            self.assertIn("keepnext", lowered)
            self.assertIn("cantsplit", lowered)
            self.assertIn("georgia", lowered)
            self.assertIn("calibri", lowered)
            self.assertIn(cb.SHADE.lower(), lowered)
            self.assertIn("SO WHAT", text)
            self.assertIn("Source: CapitalCosm", text)
            self.assertIn("+$6-10/bbl", text)
            self.assertIn("KEY FACTS", text)
            self.assertNotIn("McKinsey", text)
            noted = dict(deck)
            noted["picture_note"] = "Forge is not reachable at http://127.0.0.1:7860."
            note_path = Path(tmp) / "noted.docx"
            cb.render_docx(noted, "2026-10-09", note_path)
            note_text, _note_xml = _docx_dump(note_path)
            self.assertIn("No pictures in this file.", note_text)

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
            path = Path(tmp) / "cleaned-2026-10-09.docx"
            cb.render_docx(deck, "2026-10-09", path)
            self.assertTrue(path.is_file())
            doc = Document(str(path))
            rels = [rel.reltype for rel in doc.part.rels.values()]
            self.assertTrue(any("image" in rel for rel in rels))
            # Photo is its own full-width band. A side column squeezes the type on a phone.
            thumbs = [shape for shape in doc.inline_shapes]
            self.assertEqual(len(thumbs), 1)
            self.assertLessEqual(thumbs[0].width, Inches(cb.THUMB_IN) + 1)
            self.assertGreater(thumbs[0].width, Inches(3))
            facts = [t for t in doc.tables if "KEY FACTS" in t.cell(0, 0).text]
            self.assertEqual(len(facts), 1)
            self.assertEqual(len(facts[0].columns), 1)

    def test_thumbnail_shrinks_large_png_to_jpeg(self) -> None:
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (1024, 1024), (10, 120, 200)).save(buf, format="PNG")
        thumb = cb._thumbnail(buf.getvalue())
        with Image.open(io.BytesIO(thumb)) as img:
            self.assertEqual(img.format, "JPEG")
            self.assertLessEqual(max(img.size), cb.THUMB_PX)
            self.assertGreater(img.size[0], img.size[1])
        self.assertEqual(cb._thumbnail(b"not an image"), b"not an image")

    def test_source_colors_are_stable_per_section(self) -> None:
        items = [{"source": "A"}, {"source": "B"}, {"source": "A"}]
        colors = cb.source_colors(items)
        self.assertEqual(list(colors), ["A", "B"])
        self.assertNotEqual(colors["A"], colors["B"])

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
                with patch.object(cb, "ensure_forge_running", return_value="Forge up"):
                    with patch.object(cb, "forge_image", return_value=None):
                        with patch.object(cb, "docx_to_pdf", return_value=None):
                            out = cb.run_cleaned_brief(digest, with_images=True)
            self.assertEqual(chat.call_count, 0)
            self.assertEqual(out.name, "cleaned-2026-10-09.docx")
            text, _xml = _docx_dump(out)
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
                with patch.object(cb, "ensure_forge_running", return_value="Forge up"):
                    with patch.object(cb, "forge_image", return_value=None):
                        with patch.object(cb, "docx_to_pdf", return_value=None):
                            out = cb.run_cleaned_brief(digest)
            self.assertTrue(out.is_file())
            self.assertEqual(out.suffix, ".docx")
            text, _xml = _docx_dump(out)
            self.assertIn("CapitalCosm", text)


class ForgeClientTests(unittest.TestCase):
    def test_image_subject_uses_title_bluf_and_first_fact(self) -> None:
        subject = cb._image_subject(
            {
                "action_title": "Medicare payments start",
                "bluf": "Seniors can claim the new payment.",
                "key_facts": ["The payment is $90."],
            }
        )
        self.assertIn("Medicare payments start", subject)
        self.assertIn("Seniors can claim", subject)
        self.assertIn("$90", subject)

    def test_forge_image_returns_none_when_unreachable(self) -> None:
        import forge_client as fc

        with patch.object(fc, "forge_probe", return_value="down"):
            self.assertIsNone(fc.forge_image("Food prices constrain trade."))

    def test_txt2img_sends_stock_prompt_and_anatomy_negative(self) -> None:
        import forge_client as fc

        captured: dict = {}

        class Resp:
            ok = True
            status_code = 200

            def json(self):
                return {"images": [base64.b64encode(b"\x89PNG").decode()]}

        def post(url, json, timeout):
            captured["json"] = json
            return Resp()

        with patch.object(fc, "forge_probe", return_value="ok"):
            with patch.object(fc, "ensure_checkpoint", return_value="Forge checkpoint dreamshaper_8.safetensors") as load:
                with patch.object(fc.requests, "post", side_effect=post):
                    png = fc.forge_image(
                        "Medicare clinic paperwork on a desk",
                        source="ClearValue Tax",
                    )
        self.assertTrue(png)
        load.assert_called_once_with("dreamshaper")
        self.assertTrue(captured["json"]["send_images"])
        self.assertIn("stock photo of Medicare clinic paperwork", captured["json"]["prompt"])
        self.assertIn("glowing lines and particles", captured["json"]["prompt"])
        self.assertIn("no text", captured["json"]["prompt"])
        self.assertIn("no letters", captured["json"]["prompt"])
        self.assertIn("no script", captured["json"]["prompt"])
        self.assertIn("no signage", captured["json"]["prompt"])
        neg = captured["json"]["negative_prompt"]
        self.assertIn("(face:1.6)", neg)
        self.assertIn("(lettering:1.7)", neg)
        self.assertIn("(script:1.7)", neg)
        self.assertIn("(writing:1.7)", neg)
        self.assertIn("(deformed iris, deformed pupils", neg)
        self.assertIn("long neck", neg)
        self.assertIn("flag", neg)
        self.assertIn("uniform insignia", neg)
        self.assertIn("gore", neg)
        self.assertTrue(neg.endswith("oversaturated"))
        self.assertNotIn("[", neg)

    def test_section_styles(self) -> None:
        import forge_client as fc

        self.assertEqual(fc.style_for("ThePrint", "Delhi garbage collection")["model"], "realistic")
        self.assertIn("government building", fc.style_for("ThePrint", "Madras HC judgment")["suffix"])
        self.assertIn("duotone", fc.style_for("ThePrint", "MPs hold a protest at Vijay Chowk")["suffix"])
        self.assertIn("duotone", fc.style_for("ThePrint", "Opposition vote chori campaign")["suffix"])
        self.assertIn("chess pieces", fc.style_for("Looking for Black Swans", "trade deficit")["suffix"])
        self.assertIn("chess pieces", fc.style_for("The Duran", "NATO and Ukraine")["suffix"])
        self.assertEqual(fc.style_for("Looking for Black Swans")["model"], "dreamshaper")
        self.assertIn("cinematic wide shot", fc.style_for("Mario Nawfal", "tankers")["suffix"])
        self.assertEqual(fc.style_for("Mario Nawfal")["model"], "realistic")
        self.assertIn("glowing lines", fc.style_for("ClearValue Tax", "Medicare")["suffix"])
        self.assertIn("sepia", fc.style_for("The Burning Archive", "anniversary")["suffix"])
        self.assertIn("editorial news photograph", fc.style_for("X desk", "gold")["suffix"])
        self.assertIn("photo, realistic", fc.STYLES["vector"]["negative_extra"])

    def test_scene_subject_drops_people_and_keeps_the_topic(self) -> None:
        import forge_client as fc

        medicare = fc.scene_subject("Trump's New $90 Medicare Payments — Who Qualifies?")
        self.assertNotIn("Trump", medicare)
        self.assertIn("Medicare", medicare)
        self.assertIn("$90", medicare)

        prices = fc.scene_subject("Alasdair Macleod treats food prices as the binding constraint.")
        self.assertNotIn("Alasdair", prices)
        self.assertNotIn("Macleod", prices)
        self.assertIn("food prices", prices)

        sea = fc.scene_subject("Traffic through the Red Sea is the risk.")
        self.assertIn("Red Sea", sea)

        payment = fc.scene_subject("Seniors can claim the new payment.")
        self.assertNotIn("Seniors", payment)
        self.assertIn("payment", payment)

        paper = fc.scene_subject("A newspaper headline about Medicare payments")
        self.assertNotIn("newspaper", paper.lower())
        self.assertNotIn("headline", paper.lower())
        self.assertIn("Medicare", paper)

    def test_choose_checkpoint_prefers_dreamshaper_8_over_xl_and_realistic(self) -> None:
        import forge_client as fc

        models = [
            {
                "title": "Realistic_Vision_V5.1.safetensors [aaa]",
                "model_name": "Realistic_Vision_V5.1",
                "filename": "Realistic_Vision_V5.1.safetensors",
            },
            {
                "title": "DreamShaperXL_Turbo.safetensors [bbb]",
                "model_name": "DreamShaperXL_Turbo",
                "filename": "DreamShaperXL_Turbo.safetensors",
            },
            {
                "title": "dreamshaper_8.safetensors [ccc]",
                "model_name": "dreamshaper_8",
                "filename": r"D:\models\dreamshaper_8.safetensors",
            },
            {
                "title": "dreamshaper_7.safetensors [ddd]",
                "model_name": "dreamshaper_7",
                "filename": "dreamshaper_7.safetensors",
            },
        ]
        self.assertEqual(
            fc.choose_checkpoint(models, "dreamshaper"),
            "dreamshaper_8.safetensors [ccc]",
        )
        self.assertIsNone(fc.choose_checkpoint(models, "missing-model"))

    def test_ensure_dreamshaper_posts_options_once(self) -> None:
        import forge_client as fc

        fc._checkpoint_ready = None
        fc._checkpoint_announced = False
        fc._checkpoint_message = ""
        fc._loaded_needle = ""
        models = [
            {
                "title": "dreamshaper_8.safetensors [ccc]",
                "model_name": "dreamshaper_8",
                "filename": "dreamshaper_8.safetensors",
            }
        ]
        posts: list[dict] = []

        class Resp:
            ok = True
            status_code = 200

        def post(url, json, timeout):
            posts.append(json)
            return Resp()

        with patch.object(fc, "list_sd_models", return_value=models):
            with patch.object(fc.requests, "post", side_effect=post):
                first = fc.ensure_dreamshaper()
                second = fc.ensure_dreamshaper()
        self.assertEqual(first, "Forge checkpoint dreamshaper_8.safetensors [ccc]")
        self.assertEqual(second, first)
        self.assertEqual(posts, [{"sd_model_checkpoint": "dreamshaper_8.safetensors [ccc]"}])
        fc._checkpoint_ready = None
        fc._checkpoint_announced = False
        fc._checkpoint_message = ""
        fc._loaded_needle = ""

    def test_missing_dreamshaper_reports_installed_models(self) -> None:
        import forge_client as fc

        fc._checkpoint_ready = None
        fc._checkpoint_announced = False
        fc._checkpoint_message = ""
        fc._loaded_needle = ""
        models = [{"title": "Realistic_Vision.safetensors", "model_name": "Realistic_Vision", "filename": "Realistic_Vision.safetensors"}]
        with patch.object(fc, "list_sd_models", return_value=models):
            status = fc.ensure_dreamshaper()
        self.assertIn("no checkpoint matching", status.lower())
        self.assertIn("Realistic_Vision", status)
        self.assertIsNone(fc._checkpoint_ready)
        fc._checkpoint_announced = False

    def test_placeholder_bat_uses_the_installed_forge(self) -> None:
        import forge_client as fc

        with tempfile.TemporaryDirectory() as tmp:
            bat = Path(tmp) / "webui-user.bat"
            bat.write_text("@echo off\n", encoding="utf-8")
            with patch.object(fc, "FORGE_BAT", r"D:\path\to\stable-diffusion-webui-forge\webui-user.bat"):
                with patch.object(fc, "DEFAULT_FORGE_BAT", str(bat)):
                    resolved, note = fc._resolve_forge_bat()
        self.assertEqual(resolved, bat)
        self.assertIn("path\\to\\stable-diffusion-webui-forge", note or "")

    def test_ensure_forge_running_warns_when_bat_missing(self) -> None:
        import forge_client as fc

        # Both paths missing: the fallback must not find (and launch) a real install.
        with patch.object(fc, "forge_probe", return_value="down"):
            with patch.object(fc, "FORGE_BAT", r"D:\missing\webui-user.bat"):
                with patch.object(fc, "DEFAULT_FORGE_BAT", r"D:\missing-too\webui-user.bat"):
                    with patch.object(fc.subprocess, "Popen") as popen:
                        status = fc.ensure_forge_running()
        popen.assert_not_called()
        self.assertIn("unavailable", status.lower())

    def test_api_disabled_does_not_start_a_second_forge(self) -> None:
        import forge_client as fc

        clock = {"t": 0.0}

        def tick(seconds: float) -> None:
            clock["t"] += seconds

        with patch.object(fc, "forge_probe", return_value="api-disabled"):
            with patch.object(fc, "_start_forge_process") as start:
                with patch.object(fc.time, "monotonic", side_effect=lambda: clock["t"]):
                    with patch.object(fc.time, "sleep", side_effect=tick):
                        status = fc.ensure_forge_running(unload=False)
        start.assert_not_called()
        self.assertIn("--api", status)
        self.assertIn("unavailable", status.lower())

    def test_api_404_while_forge_boots_is_not_api_off(self) -> None:
        # Forge serves the UI before it mounts /sdapi, so 404 is normal for a few seconds.
        import forge_client as fc

        states = iter(["down", "api-disabled", "api-disabled", "ok"])
        with patch.object(fc, "forge_probe", side_effect=lambda *a, **k: next(states)):
            with patch.object(fc, "_start_forge_process", return_value=None) as start:
                with patch.object(fc.time, "sleep"):
                    status = fc.ensure_forge_running(unload=False)
        start.assert_called_once()
        self.assertIn("Forge started", status)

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

    def test_start_runs_bat_by_full_path(self) -> None:
        import forge_client as fc

        with tempfile.TemporaryDirectory() as tmp:
            bat = Path(tmp) / "webui-user.bat"
            bat.write_text("@echo off\n", encoding="utf-8")
            with patch.object(fc, "FORGE_BAT", str(bat)):
                with patch.object(fc.sys, "platform", "win32"):
                    with patch.object(fc.subprocess, "Popen") as popen:
                        err = fc._start_forge_process()
        self.assertIsNone(err)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:2], ["cmd", "/c"])
        self.assertTrue(Path(argv[2]).is_absolute())
        self.assertEqual(Path(argv[2]).name, "webui-user.bat")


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


class PdfTests(unittest.TestCase):
    def test_pdf_sits_beside_the_docx(self) -> None:
        docx, pdf = cb._render_targets(None, Path("summaries/digest_20261009.docx"), "2026-10-09")
        self.assertEqual(docx.name, "cleaned-2026-10-09.docx")
        self.assertEqual(pdf.name, "cleaned-2026-10-09.pdf")
        docx, pdf = cb._render_targets(Path("summaries/brief.pdf"), Path("x.docx"), "2026-10-09")
        self.assertEqual(docx.name, "brief.docx")
        self.assertEqual(pdf.name, "brief.pdf")

    def test_windows_word_writes_the_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "cleaned-2026-10-09.docx"
            src.write_bytes(b"PK")
            pdf = Path(tmp) / "cleaned-2026-10-09.pdf"

            def fake_run(cmd, **kwargs):
                self.assertEqual(cmd[0], "powershell")
                script = Path(cmd[-1]).read_text(encoding="utf-8")
                self.assertIn("ExportAsFixedFormat", script)
                self.assertIn("$started", script)
                Path(kwargs["env"]["CLEANED_PDF"]).write_bytes(b"%PDF-1.4\n")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(cb.sys, "platform", "win32"):
                with patch.object(cb.subprocess, "run", side_effect=fake_run):
                    with patch.object(cb, "_soffice_to_pdf") as soffice:
                        made = cb.docx_to_pdf(src, pdf)
            soffice.assert_not_called()
            self.assertEqual(made, pdf.resolve())
            self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))

    def test_soffice_copies_pdf_when_word_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "cleaned-2026-10-09.docx"
            src.write_bytes(b"PK")
            pdf = Path(tmp) / "custom.pdf"

            def fake_run(cmd, **kwargs):
                outdir = Path(cmd[cmd.index("--outdir") + 1])
                (outdir / "cleaned-2026-10-09.pdf").write_bytes(b"%PDF-1.4\n")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(cb.sys, "platform", "linux"):
                with patch.object(cb, "_find_soffice", return_value="/usr/bin/soffice"):
                    with patch.object(cb.subprocess, "run", side_effect=fake_run):
                        made = cb.docx_to_pdf(src, pdf)
            self.assertEqual(made, pdf.resolve())
            self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))

    def test_missing_converter_keeps_the_docx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "cleaned-2026-10-09.docx"
            src.write_bytes(b"PK")
            with patch.object(cb.sys, "platform", "linux"):
                with patch.object(cb, "_find_soffice", return_value=None):
                    self.assertIsNone(cb.docx_to_pdf(src, Path(tmp) / "cleaned-2026-10-09.pdf"))

    def test_run_returns_the_pdf_and_keeps_the_docx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            digest = Path(tmp) / "digest_20261009.docx"
            _digest(digest)
            pdf = Path(tmp) / "cleaned-2026-10-09.pdf"

            def convert(docx_path, pdf_path=None):
                target = Path(pdf_path or docx_path.with_suffix(".pdf"))
                target.write_bytes(b"%PDF-1.4\n")
                return target

            with patch.object(cb, "ensure_forge_running", return_value="Forge up"):
                with patch.object(cb, "forge_image", return_value=None):
                    with patch.object(cb, "docx_to_pdf", side_effect=convert):
                        out = cb.run_cleaned_brief(digest, with_images=True)
            self.assertEqual(out, pdf)
            self.assertTrue((Path(tmp) / "cleaned-2026-10-09.docx").is_file())
            self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))

    def test_telegram_mime_for_pdf(self) -> None:
        import yt_summarize as yts

        self.assertEqual(yts._document_mime(Path("cleaned-2026-10-09.pdf")), "application/pdf")


if __name__ == "__main__":
    unittest.main()
