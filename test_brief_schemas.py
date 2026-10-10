"""Brief JSON schemas and none-sentinel handling (no live LLM)."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

import brief_core as bc


class SentinelTests(unittest.TestCase):
    def test_none_string_becomes_none(self) -> None:
        self.assertIsNone(bc.none_sentinel("none"))
        self.assertIsNone(bc.none_sentinel("None"))
        self.assertEqual(bc.none_sentinel("US"), "US")

    def test_normalize_maps_pack_enums_and_derives_desk(self) -> None:
        row = {
            "headline": "Fed holds",
            "bullets": ["He says the Federal Reserve will hold."],
            "implication": "none",
            "region": "US",
            "asset_class": "rates",
            "catalysts": [],
            "source": "The Duran",
            "title": "",
            "url": "",
        }
        item = bc.normalize_item(row, source="The Duran", source_text="The Federal Reserve will hold rates.")
        self.assertIsNotNone(item)
        self.assertEqual(item["implication"], "")
        self.assertEqual(item["region"], "us")
        self.assertEqual(item["asset_class"], "rates-fi")
        self.assertEqual(item["desk"], "markets")
        self.assertIn(item["conviction"], {"high", "med", "low"})
        self.assertNotIn("conviction", row)  # model field unused

    def test_drops_powell_headline_absent_from_capitalcosm_source(self) -> None:
        # 2026-10-07 Telegram brief invented this on the Alasdair Macleod item.
        # The digest section never names Powell; the #src tag is only the section.
        source = (
            "Alistair Mloud argues that rising bond yields and credit default swap "
            "premiums are creating a global debt trap. He cites a jump from 33% to 80% "
            "in France. He expects US 10-year yields to reach 14% by year-end."
        )
        row = {
            "headline": (
                "Federal Reserve Chair Jerome Powell signals potential rate cuts "
                "amid cooling inflation data."
            ),
            "bullets": [
                "Inflation figures have dropped to their lowest level in over two years.",
                "The Fed is considering a reduction in the federal funds target range.",
            ],
            "implication": "none",
            "region": "none",
            "asset_class": "none",
            "catalysts": ["Federal Reserve policy meeting"],
            "source": "CapitalCosm",
        }
        item = bc.normalize_item(row, source="CapitalCosm", source_text=source)
        self.assertIsNone(item)

    def test_keeps_headline_whose_names_are_in_source(self) -> None:
        source = "Omar Abdullah warns the Form 6 process is already active in Jammu and Kashmir."
        row = {
            "headline": "Omar Abdullah warns the Form 6 process is active.",
            "bullets": ["The process is already active in Jammu and Kashmir."],
            "implication": "none",
            "region": "none",
            "asset_class": "none",
            "catalysts": [],
        }
        item = bc.normalize_item(row, source="ThePrint", source_text=source)
        self.assertIsNotNone(item)
        self.assertIn("Omar Abdullah", item["headline"])

    def test_bluf_drops_powell_not_in_item_sources(self) -> None:
        items = [
            {
                "headline": "Bond yields are driving a debt trap.",
                "bullets": ["Credit default swap rates jumped from 33% to 80%."],
                "implication": "",
                "conviction": "high",
                "desk": "markets",
                "region": "none",
                "asset_class": "rates-fi",
                "source": "CapitalCosm",
                "source_text": (
                    "Bond yields and credit default swap rates jumped from 33% to 80%."
                ),
                "catalysts": [],
            }
        ]
        payload = (
            '{"bluf":["Federal Reserve Chair Jerome Powell signals potential rate cuts.",'
            '"Bond yields are driving a debt trap."],"watch_ahead":[]}'
        )
        with patch.object(bc, "openrouter_chat", return_value=payload):
            bluf, _watch = bc.synthesize_bluf_watch(items, "Bond yields.", "qwen3.5:2b")
        joined = " ".join(bluf)
        self.assertNotIn("Powell", joined)
        self.assertNotIn("Jerome", joined)
        self.assertTrue(any("Bond yields" in line or "debt" in line.lower() for line in bluf))

    def test_india_text_derives_india_desk(self) -> None:
        row = {
            "headline": "RBI holds",
            "bullets": ["RBI kept the repo rate unchanged."],
            "implication": "none",
            "region": "IN",
            "asset_class": "none",
            "catalysts": [],
        }
        item = bc.normalize_item(row, source="S", source_text="RBI in India held the repo rate.")
        self.assertEqual(item["desk"], "india")
        self.assertEqual(item["region"], "india")
        self.assertEqual(item["asset_class"], "none")


class SchemaAndSourceTests(unittest.TestCase):
    def test_schemas_are_objects_with_required(self) -> None:
        self.assertEqual(bc.SEGMENT_SCHEMA["type"], "object")
        self.assertIn("items", bc.SEGMENT_SCHEMA["required"])
        self.assertEqual(bc.ENRICH_SCHEMA["properties"]["region"]["enum"], bc.REGIONS)
        self.assertEqual(bc.ENRICH_SCHEMA["properties"]["asset_class"]["enum"], bc.ASSETS)
        self.assertIn("bluf", bc.SYNTH_SCHEMA["required"])

    def test_unknown_source_is_dropped(self) -> None:
        obj = {
            "items": [
                {"source": "The Duran", "title": "", "url": "", "text": "A real item."},
                {"source": "Invented Desk", "title": "", "url": "", "text": "Hallucinated."},
            ]
        }
        texts = bc._texts_from_segment_obj(obj, known_headings={"The Duran"})
        self.assertEqual(texts, ["A real item."])

    def test_segment_passes_format_schema(self) -> None:
        section = bc.DigestSection(name="The Duran", raw_text="Only one short paragraph here.")
        payload = '{"items":[{"source":"The Duran","title":"","url":"","text":"Only one short paragraph here."}]}'
        with patch.object(bc, "deterministic_segment", return_value=["Only one short paragraph here."]):
            with patch.object(bc, "openrouter_chat", return_value=payload) as chat:
                texts = bc.segment_section(section, "qwen3.5:2b")
        self.assertEqual(texts, ["Only one short paragraph here."])
        self.assertEqual(chat.call_args.kwargs.get("format"), bc.SEGMENT_SCHEMA)


def _item(**overrides: object) -> dict:
    row = {
        "headline": "10-year yield hits 4.92%",
        "bullets": ["The 10-year Treasury yield rose to 4.92%."],
        "implication": "He says refinancing gets harder.",
        "region": "us",
        "asset_class": "rates-fi",
        "conviction": "med",
        "desk": "markets",
        "source": "CapitalCosm",
        "src_slug": "capitalcosm",
        "catalysts": [],
        "source_text": "The 10-year Treasury yield rose to 4.92%.",
    }
    row.update(overrides)
    return row


class BriefRenderCleanupTests(unittest.TestCase):
    def test_omits_empty_desks_and_metadata_headers(self) -> None:
        md = bc.render_brief(
            date_iso="2026-09-11",
            items=[
                _item(),
                _item(
                    headline="TITLE: Is This The End Of The World Financial System?",
                    bullets=["TITLE: Is This The End Of The World Financial System?"],
                    desk="cross-cutting",
                ),
                _item(
                    headline="URL: https://youtu.be/LvGaZkbGtu0",
                    bullets=["URL: https://youtu.be/LvGaZkbGtu0"],
                    desk="cross-cutting",
                ),
                _item(
                    headline="ID: LvGaZkbGtu0",
                    bullets=["ID: LvGaZkbGtu0"],
                    desk="cross-cutting",
                ),
                _item(
                    headline="SOURCE: CapitalCosm",
                    bullets=["Source: CapitalCosm"],
                    desk="cross-cutting",
                ),
            ],
            bluf=[
                "TITLE: Is This The End Of The World Financial System?",
                "URL: https://youtu.be/LvGaZkbGtu0",
                "ID: LvGaZkbGtu0",
                "The 10-year yield is 4.92% as investors sell bonds.",
            ],
            watch=["PPI print this week"],
        )
        self.assertIn("## Markets", md)
        self.assertNotIn("## Commodities & Metals", md)
        self.assertNotIn("## India Macro & Domestic", md)
        self.assertNotIn("## Geopolitics & Security", md)
        self.assertNotIn("No items tagged to this desk today.", md)
        self.assertNotIn("TITLE:", md)
        self.assertNotIn("URL:", md)
        self.assertNotIn("ID:", md)
        self.assertNotIn("SOURCE:", md)
        self.assertNotIn("youtu.be", md)
        self.assertNotIn("LvGaZkbGtu0", md)
        self.assertIn("#src/capitalcosm", md)
        self.assertIn("The 10-year yield is 4.92%", md)

    def test_drops_channel_explainer_headlines(self) -> None:
        md = bc.render_brief(
            date_iso="2026-09-11",
            items=[
                _item(
                    headline="CapitalCosm provides a comprehensive overview of its investment strategy and portfolio performance.",
                    bullets=[
                        "The firm focuses on global equities, bonds, and alternative investments.",
                        "Yields rose to 4.92% on the 10-year.",
                    ],
                    desk="cross-cutting",
                ),
            ],
            bluf=["CapitalCosm provides a comprehensive overview of its investment strategy."],
            watch=[],
        )
        self.assertNotIn("provides a comprehensive overview", md)
        self.assertNotIn("investment strategy", md)
        self.assertIn("Yields rose to 4.92%", md)

    def test_helpers_classify_metadata_and_explainers(self) -> None:
        self.assertTrue(bc.is_metadata_line("TITLE: A video"))
        self.assertTrue(bc.is_metadata_line("https://youtu.be/LvGaZkbGtu0"))
        self.assertTrue(bc.is_metadata_line("LvGaZkbGtu0"))
        self.assertFalse(bc.is_metadata_line("stagflation"))
        self.assertTrue(
            bc.is_source_explainer(
                "CapitalCosm provides a comprehensive overview of its investment strategy.",
                "CapitalCosm",
            )
        )
        self.assertFalse(
            bc.is_source_explainer("The 10-year yield rose to 4.92%.", "CapitalCosm")
        )


class OutputPathTests(unittest.TestCase):
    def test_default_output_path_is_docx(self) -> None:
        digest = Path(r"D:\CR_workflow\summaries\digest_20260914.docx")
        out = bc.default_output_path(digest, "2026-09-14")
        self.assertEqual(out.name, "analyst-brief-2026-09-14.docx")
        self.assertEqual(out.suffix, ".docx")


if __name__ == "__main__":
    unittest.main()
