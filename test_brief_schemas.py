"""Brief JSON schemas and none-sentinel handling (no live LLM)."""

from __future__ import annotations

import unittest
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


if __name__ == "__main__":
    unittest.main()
