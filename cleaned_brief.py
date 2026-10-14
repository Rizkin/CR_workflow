#!/usr/bin/env python3
"""Digest .docx → cleaned-YYYY-MM-DD.pdf.

The writing rules live in prompts/daily_brief.txt. This module asks
OpenRouter (Qwen3.5 Flash by default) for JSON, drops proper names that are
not in the digest, draws a dark phone-width Word brief, and optionally places one
local Forge stock photo per item. A failed model call or a down Forge never
blocks the file — Telegram still gets the docx.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from brief_core import (
    BriefError,
    names_grounded,
    parse_digest_docx,
    strip_metadata_from_text,
)
import forge_client
from forge_client import ensure_forge_running, forge_image
from llm_client import LlmError, openrouter_chat

ROOT = Path(__file__).resolve().parent
PROMPT_PATH = ROOT / "prompts" / "daily_brief.txt"
CLEANED_MODEL = os.getenv("CLEANED_BRIEF_MODEL", "qwen/qwen3.5-flash-02-23").strip()

NAVY_HEX = "051C2C"
INK = "0B1220"
CARD = "152033"
CARD_ALT = "10192A"
ACCENT = "00A3E0"
FLASH = "5CE1FF"
SO_WHAT_HEX = "0C3344"
PHOTO_WELL = "0E1826"
SHADE = "3A2E14"
GOLD = "FFD166"

NAVY = RGBColor(0x05, 0x1C, 0x2C)
ACCENT_RGB = RGBColor(0x00, 0xA3, 0xE0)
FLASH_RGB = RGBColor(0x5C, 0xE1, 0xFF)
GOLD_RGB = RGBColor(0xFF, 0xD1, 0x66)
BODY = RGBColor(0xE7, 0xEE, 0xF5)
MUTED = RGBColor(0xA8, 0xBB, 0xCC)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
BLUF_RGB = RGBColor(0xD5, 0xE8, 0xF4)

TITLE_FONT = "Georgia"
BODY_FONT = "Calibri"
# Narrow page so a phone, which fits the page to the screen, keeps the type large.
PAGE_WIDTH = 5.5
PAGE_MARGIN_X = 0.28
PAGE_INNER = PAGE_WIDTH - (PAGE_MARGIN_X * 2)
RAIL = 0.16
NUMBER_COL = 0.72
THUMB_IN = 4.55
THUMB_PX = 560
# One color per source section, in order of first appearance. All read on navy.
SOURCE_COLORS = ("00A3E0", "FF8C42", "FFD166", "A78BFA", "2DD4BF", "FF6B6B", "7CC4FF")

_NUM_RE = re.compile(
    r"(?:\$[\d,.]+(?:-\d[\d,.]*)?(?:/[A-Za-z]+)?|"
    r"\+\$[\d,.]+(?:-\d[\d,.]*)?(?:/[A-Za-z]+)?|"
    r"~?\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?%)"
)


class CleanedBriefError(BriefError):
    pass


def cleaned_output_path(digest_path: Path, date_iso: str) -> Path:
    """Word file written before the PDF conversion. The PDF sits beside it."""
    return digest_path.parent / f"cleaned-{date_iso}.docx"


def cleaned_pdf_path(docx_path: Path) -> Path:
    return docx_path.with_suffix(".pdf")


def load_prompt() -> str:
    if not PROMPT_PATH.is_file():
        raise CleanedBriefError(f"Daily brief prompt not found: {PROMPT_PATH}")
    text = PROMPT_PATH.read_text(encoding="utf-8").strip()
    if not text:
        raise CleanedBriefError(f"Daily brief prompt is empty: {PROMPT_PATH}")
    return text


def _clip_words(text: str, limit: int) -> str:
    words = (text or "").split()
    if len(words) <= limit:
        return (text or "").strip()
    return " ".join(words[:limit]).rstrip(",;:") + "…"


def _as_lines(value: object, *, limit: int, words: int) -> list[str]:
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, list):
        raw = [str(v) for v in value]
    else:
        raw = []
    out: list[str] = []
    for line in raw:
        cleaned = _clip_words(str(line).strip().lstrip("-• ").strip(), words)
        if cleaned:
            out.append(cleaned)
        if len(out) >= limit:
            break
    return out


def _phrase_list(value: object) -> list[str]:
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, list):
        raw = [str(v) for v in value]
    else:
        raw = []
    out: list[str] = []
    for phrase in raw:
        text = " ".join(str(phrase).split())
        if text and text not in out:
            out.append(text)
    return out


def _keep_grounded(text: str, corpus: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned or not names_grounded(cleaned, corpus):
        return ""
    return cleaned


def _auto_accent(so_what: list[str]) -> str:
    for line in so_what:
        match = _NUM_RE.search(line)
        if match:
            return match.group(0)
    return ""


def normalize_deck(payload: dict, corpus: str) -> dict:
    """Drop invented names. Keep model-added ranges for quiet shading.

    Empty survivors return items=[] (caller falls back to the digest sections).
    """
    if not isinstance(payload, dict):
        raise CleanedBriefError("Model JSON was not an object.")
    items_in = payload.get("items")
    if not isinstance(items_in, list) or not items_in:
        return {"governing_thought": "", "items": []}
    items: list[dict] = []
    for raw in items_in:
        if not isinstance(raw, dict):
            continue
        title = _keep_grounded(_clip_words(str(raw.get("action_title") or ""), 20), corpus)
        bluf = _keep_grounded(_clip_words(str(raw.get("bluf") or ""), 40), corpus)
        if not title or not bluf:
            continue
        key_facts = [
            line
            for line in (
                _keep_grounded(s, corpus)
                for s in _as_lines(raw.get("key_facts"), limit=5, words=24)
            )
            if line
        ]
        drivers = [
            line
            for line in (
                _keep_grounded(s, corpus)
                for s in _as_lines(raw.get("drivers"), limit=4, words=18)
            )
            if line
        ]
        so_what = [
            line
            for line in (
                _keep_grounded(s, corpus)
                for s in _as_lines(raw.get("so_what"), limit=4, words=24)
            )
            if line
        ]
        if not so_what:
            continue
        confidence = _keep_grounded(_clip_words(str(raw.get("confidence") or ""), 45), corpus)
        watch = [
            line
            for line in (
                _keep_grounded(s, corpus)
                for s in _as_lines(raw.get("watch"), limit=4, words=18)
            )
            if line
        ]
        source = _keep_grounded(str(raw.get("source") or "").strip(), corpus)
        blob = " ".join([title, bluf, *key_facts, *drivers, *so_what, confidence, *watch])
        shaded = [
            phrase
            for phrase in _phrase_list(raw.get("shaded_phrases"))
            if phrase in blob and names_grounded(phrase, corpus)
        ]
        accent = " ".join(str(raw.get("accent_phrase") or "").split())
        joined_so = " ".join(so_what)
        if not accent or accent not in joined_so or not names_grounded(accent, corpus):
            accent = _auto_accent(so_what)
        items.append(
            {
                "action_title": title,
                "bluf": bluf,
                "key_facts": key_facts,
                "drivers": drivers,
                "so_what": so_what,
                "accent_phrase": accent,
                "shaded_phrases": shaded,
                "confidence": confidence,
                "watch": watch,
                "source": source,
                "image_bytes": None,
            }
        )
    thought = _keep_grounded(_clip_words(str(payload.get("governing_thought") or ""), 40), corpus)
    if not thought and items:
        thought = items[0]["action_title"]
    return {"governing_thought": thought or "", "items": items}


def parse_model_json(raw: str) -> dict:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise CleanedBriefError("Model did not return JSON.")
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError as e:
            raise CleanedBriefError(f"Model JSON could not be parsed: {e}") from e
    if not isinstance(data, dict):
        raise CleanedBriefError("Model JSON was not an object.")
    return data


def _digest_corpus(parsed) -> str:
    parts = [parsed.tldr or ""]
    for section in parsed.sections:
        parts.append(section.name)
        parts.append(strip_metadata_from_text(section.raw_text) or section.raw_text)
    return "\n\n".join(p for p in parts if p and p.strip())


def _digest_prompt(parsed, date_iso: str) -> str:
    blocks = [f"DATE: {date_iso}"]
    if parsed.tldr:
        blocks.append(f"TL;DR:\n{parsed.tldr}")
    for section in parsed.sections:
        body = strip_metadata_from_text(section.raw_text) or section.raw_text
        blocks.append(f"SOURCE: {section.name}\n{body}")
    blocks.append("Write the daily brief from this digest only.")
    return "\n\n".join(blocks)


def videos_from_section(name: str, raw_text: str) -> list[dict]:
    """One record per video (or the X desk) inside a digest channel section.

    Each video is the block that starts at a TL;DR. The line just before that
    TL;DR is the title. Key-point lines stay on that video and are not treated
    as the next title.
    """
    blocks = [" ".join(b.split()) for b in re.split(r"\n\s*\n", raw_text or "") if b.strip()]
    tldr_at = [i for i, b in enumerate(blocks) if re.match(r"(?i)^tl;dr\b", b)]
    videos: list[dict] = []
    for n, i in enumerate(tldr_at):
        end = tldr_at[n + 1] if n + 1 < len(tldr_at) else len(blocks)
        title = ""
        if i > 0:
            prev = blocks[i - 1]
            if not re.match(r"(?i)^(key points|note:|tl;dr)\b", prev):
                title = prev
        bluf = re.sub(r"(?i)^tl;dr\s*:?\s*", "", blocks[i]).strip()
        facts: list[str] = []
        for b in blocks[i + 1 : end]:
            if re.match(r"(?i)^(key points|note:)\b", b):
                continue
            facts.append(b.lstrip("-• ").strip())
        if n + 1 < len(tldr_at) and facts:
            next_title = blocks[tldr_at[n + 1] - 1]
            if facts[-1] == next_title:
                facts.pop()
        if bluf in {"[unclear]", ""}:
            bluf = facts[0] if facts else (title or name)
        videos.append(
            {
                "action_title": (title or name).strip(),
                "bluf": bluf.strip(),
                "key_facts": facts,
                "source": name,
            }
        )
    return videos


def deck_from_digest(parsed) -> dict:
    """Keep every digest video. Do not ask a model to drop or rewrite them."""
    items: list[dict] = []
    for section in parsed.sections:
        for video in videos_from_section(section.name, section.raw_text):
            bluf = video["bluf"]
            facts = video["key_facts"]
            so = [bluf] if bluf else facts[:1]
            items.append(
                {
                    "action_title": video["action_title"],
                    "bluf": bluf,
                    "key_facts": facts,
                    "drivers": [],
                    "so_what": so,
                    "accent_phrase": _auto_accent(facts + so),
                    "shaded_phrases": [],
                    "confidence": "",
                    "watch": [],
                    "source": video["source"],
                    "image_bytes": None,
                }
            )
    if not items:
        return fallback_deck(parsed)
    thought = items[0]["bluf"] or items[0]["action_title"]
    return {"governing_thought": thought, "items": items}


def fallback_deck(parsed) -> dict:
    """One section when the model call or grounding yields nothing."""
    items: list[dict] = []
    for section in parsed.sections:
        body = strip_metadata_from_text(section.raw_text) or section.raw_text or ""
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        name = (section.name or "Digest section").strip()
        title = _clip_words(name, 20) or "Digest section"
        bluf = _clip_words(lines[0] if lines else name, 40)
        facts = [_clip_words(ln, 24) for ln in lines[1:5]]
        so = [_clip_words(lines[0], 24)] if lines else [f"See the {name} section in the digest."]
        items.append(
            {
                "action_title": title,
                "bluf": bluf,
                "key_facts": facts,
                "drivers": [],
                "so_what": so,
                "accent_phrase": _auto_accent(so),
                "shaded_phrases": [],
                "confidence": "",
                "watch": [],
                "source": name,
                "image_bytes": None,
            }
        )
    if not items:
        tldr = (parsed.tldr or "").strip() or "Daily digest"
        items.append(
            {
                "action_title": _clip_words(tldr, 20),
                "bluf": _clip_words(tldr, 40),
                "key_facts": [],
                "drivers": [],
                "so_what": [_clip_words(tldr, 24)],
                "accent_phrase": "",
                "shaded_phrases": [],
                "confidence": "",
                "watch": [],
                "source": "Digest",
                "image_bytes": None,
            }
        )
    return {"governing_thought": items[0]["action_title"], "items": items}


def _set_run_font(run, name: str, size_pt: float, color: RGBColor, *, bold: bool = False) -> None:
    run.font.name = name
    run.font.size = Pt(size_pt)
    run.bold = bold
    run.italic = False
    run.font.color.rgb = color
    r_pr = run._element.get_or_add_rPr()
    r_fonts = r_pr.find(qn("w:rFonts"))
    if r_fonts is None:
        r_fonts = OxmlElement("w:rFonts")
        r_pr.insert(0, r_fonts)
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        r_fonts.set(qn(attr), name)


def _shade_run(run, fill: str) -> None:
    r_pr = run._element.get_or_add_rPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    r_pr.append(shd)


def _mark_spans(text: str, accent: str, shaded: list[str], *, allow_accent: bool) -> list[tuple[str, str]]:
    """Split text into (kind, piece) where kind is plain, accent, or shade."""
    ranges: list[tuple[int, int, str]] = []
    if allow_accent and accent and accent in text:
        start = text.find(accent)
        ranges.append((start, start + len(accent), "accent"))
    occupied = ranges[:]
    for phrase in shaded:
        if not phrase or phrase == accent:
            continue
        start = 0
        while True:
            found = text.find(phrase, start)
            if found < 0:
                break
            end = found + len(phrase)
            if any(not (end <= a or found >= b) for a, b, _ in occupied):
                start = end
                continue
            ranges.append((found, end, "shade"))
            occupied.append((found, end, "shade"))
            start = end
    ranges.sort(key=lambda item: item[0])
    pieces: list[tuple[str, str]] = []
    cursor = 0
    for start, end, kind in ranges:
        if start > cursor:
            pieces.append(("plain", text[cursor:start]))
        pieces.append((kind, text[start:end]))
        cursor = end
    if cursor < len(text):
        pieces.append(("plain", text[cursor:]))
    return pieces or [("plain", text)]


def _write_marked(
    paragraph,
    text: str,
    *,
    accent: str,
    shaded: list[str],
    accent_state: dict,
    font_name: str,
    size_pt: float,
    color: RGBColor,
    bold: bool = False,
    allow_accent: bool = False,
) -> None:
    use_accent = allow_accent and not accent_state["used"]
    for kind, piece in _mark_spans(text, accent, shaded, allow_accent=use_accent):
        run = paragraph.add_run(piece)
        if kind == "accent":
            run_color = FLASH_RGB
        elif kind == "shade":
            run_color = GOLD_RGB
        else:
            run_color = color
        _set_run_font(run, font_name, size_pt, run_color, bold=bold or kind == "accent")
        if kind == "accent":
            accent_state["used"] = True
        elif kind == "shade":
            _shade_run(run, SHADE)


def _space(paragraph, *, before: float = 0, after: float = 4) -> None:
    paragraph.paragraph_format.space_before = Pt(before)
    paragraph.paragraph_format.space_after = Pt(after)
    paragraph.paragraph_format.line_spacing = 1.15


def _keep_heading(paragraph) -> None:
    """Keep a heading on one page and with the paragraph that follows it."""
    paragraph.paragraph_format.keep_together = True
    paragraph.paragraph_format.keep_with_next = True


def _cant_split_row(row) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:cantSplit")) is None:
        tr_pr.append(OxmlElement("w:cantSplit"))


def _shade_cell(cell, fill: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    for child in list(tc_pr):
        if child.tag == qn("w:shd"):
            tc_pr.remove(child)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    tc_pr.append(shd)


def _cell_margins(cell, *, top: int = 80, bottom: int = 80, left: int = 140, right: int = 120) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    for child in list(tc_pr):
        if child.tag == qn("w:tcMar"):
            tc_pr.remove(child)
    tc_mar = OxmlElement("w:tcMar")
    for edge, val in (("top", top), ("left", left), ("bottom", bottom), ("right", right)):
        node = OxmlElement(f"w:{edge}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)
    tc_pr.append(tc_mar)


def _valign(cell, val: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    align = OxmlElement("w:vAlign")
    align.set(qn("w:val"), val)
    tc_pr.append(align)


def _cell_width(cell, inches: float) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_w = OxmlElement("w:tcW")
    tc_w.set(qn("w:w"), str(int(inches * 1440)))
    tc_w.set(qn("w:type"), "dxa")
    tc_pr.append(tc_w)


def _prepare_table(table, widths: list[float]) -> None:
    table.autofit = False
    tbl = table._tbl
    tbl_pr = tbl.tblPr
    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:w"), str(int(sum(widths) * 1440)))
    tbl_w.set(qn("w:type"), "dxa")
    tbl_pr.append(tbl_w)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "nil")
        borders.append(el)
    tbl_pr.append(borders)
    grid = tbl.find(qn("w:tblGrid"))
    if grid is not None:
        tbl.remove(grid)
    grid = OxmlElement("w:tblGrid")
    for width in widths:
        col = OxmlElement("w:gridCol")
        col.set(qn("w:w"), str(int(width * 1440)))
        grid.append(col)
    tbl_pr.addnext(grid)
    for row in table.rows:
        for cell, width in zip(row.cells, widths):
            _cell_width(cell, width)


def _set_dark_page(doc: Document) -> None:
    """Paint the page itself, so the margins are dark when Word shows backgrounds."""
    background = OxmlElement("w:background")
    background.set(qn("w:color"), INK)
    doc.element.insert(0, background)
    settings = doc.settings.element
    if settings.find(qn("w:displayBackgroundShape")) is None:
        settings.append(OxmlElement("w:displayBackgroundShape"))


def _clear_body(doc: Document) -> None:
    body = doc.element.body
    for child in list(body):
        if child.tag == qn("w:sectPr"):
            continue
        body.remove(child)


def _callout_border(cell, *, top: bool = True, bottom: bool = True) -> None:
    """Accent frame. A callout split into one row per line draws top/bottom only at its ends."""
    tc_pr = cell._tc.get_or_add_tcPr()
    borders = OxmlElement("w:tcBorders")
    none = ("nil", "0", "auto")
    for edge, spec in (
        ("top", ("single", "12", ACCENT) if top else none),
        ("left", ("single", "28", ACCENT)),
        ("bottom", ("single", "12", ACCENT) if bottom else none),
        ("right", ("single", "8", ACCENT)),
    ):
        el = OxmlElement(f"w:{edge}")
        val, sz, color = spec
        el.set(qn("w:val"), val)
        el.set(qn("w:sz"), sz)
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), color)
        borders.append(el)
    tc_pr.append(borders)


def _label_rule(paragraph) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    p_bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), ACCENT)
    p_bdr.append(bottom)
    p_pr.append(p_bdr)


def _banner(doc: Document, lines: list[tuple[str, str, float, RGBColor, bool]]) -> None:
    table = doc.add_table(rows=1, cols=2)
    _prepare_table(table, [RAIL, PAGE_INNER - RAIL])
    rail, main = table.rows[0].cells
    _shade_cell(rail, ACCENT)
    _shade_cell(main, NAVY_HEX)
    _cell_margins(rail, top=40, bottom=40, left=0, right=0)
    _cell_margins(main, top=100, bottom=90, left=160, right=140)
    _valign(rail, "center")
    _valign(main, "center")
    first = True
    for text, font, size, color, bold in lines:
        if not text:
            continue
        paragraph = main.paragraphs[0] if first else main.add_paragraph()
        if first:
            paragraph.clear()
            first = False
        _space(paragraph, before=0, after=2)
        _keep_heading(paragraph)
        run = paragraph.add_run(text)
        _set_run_font(run, font, size, color, bold=bold)
    if first:
        main.paragraphs[0].clear()
    _cant_split_row(table.rows[0])


def _add_marked_lines(
    cell,
    lines: list[tuple[str, str, float, RGBColor, bool, bool]],
    *,
    accent: str,
    shaded: list[str],
    accent_state: dict,
    label_rule: bool = False,
    bullet_hex: str = ACCENT,
) -> None:
    first = True
    for text, font, size, color, bold, allow_accent in lines:
        if not text:
            continue
        paragraph = cell.paragraphs[0] if first else cell.add_paragraph()
        if first:
            paragraph.clear()
            first = False
        _space(paragraph, before=2 if not first else 0, after=3)
        if bold:
            _keep_heading(paragraph)
        if label_rule and bold and not allow_accent:
            _label_rule(paragraph)
        if text.startswith("•  "):
            text = text[3:]
            paragraph.paragraph_format.left_indent = Pt(14)
            paragraph.paragraph_format.first_line_indent = Pt(-14)
            glyph = paragraph.add_run("▸  ")
            _set_run_font(glyph, font, size, RGBColor.from_string(bullet_hex), bold=True)
        _write_marked(
            paragraph,
            text,
            accent=accent,
            shaded=shaded,
            accent_state=accent_state,
            font_name=font,
            size_pt=size,
            color=color,
            bold=bold,
            allow_accent=allow_accent,
        )


def _image_subject(item: dict) -> str:
    """Title plus the judgment and the first fact, so the photo matches the item."""
    parts: list[str] = []
    for text in (item.get("action_title"), item.get("bluf")):
        cleaned = " ".join(str(text or "").split())
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    facts = item.get("key_facts") or []
    if facts:
        fact = " ".join(str(facts[0]).split())
        if fact and fact not in parts:
            parts.append(fact)
    return ". ".join(parts)[:480]


def _attach_images(deck: dict) -> None:
    status = ensure_forge_running(unload=False)
    print(f"[forge] {status}")
    lowered = status.lower()
    if "unavailable" in lowered or "did not answer" in lowered:
        deck["picture_note"] = status
        return
    forge_client.last_image_error = ""
    for item in deck["items"]:
        png = forge_image(_image_subject(item), source=str(item.get("source") or ""))
        item["image_bytes"] = png
    got = sum(1 for it in deck["items"] if it.get("image_bytes"))
    if got == 0:
        deck["picture_note"] = forge_client.last_image_error or status


def _bullet_lines(
    label: str,
    rows: list[str],
    *,
    allow_accent: bool,
) -> list[tuple[str, str, float, RGBColor, bool, bool]]:
    lines = [(label, BODY_FONT, 13, FLASH_RGB, True, False)]
    lines.extend((f"•  {row}", BODY_FONT, 16, BODY, False, allow_accent) for row in rows if row)
    return lines


def _thumbnail(image_bytes: bytes) -> bytes:
    """Wide JPEG banner. A square Forge frame would eat the phone page."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            img = img.convert("RGB")
            w, h = img.size
            if w >= 2 and h >= 2:
                target = 16 / 9
                if w / h > target:
                    new_w = max(1, int(round(h * target)))
                    left = max(0, (w - new_w) // 2)
                    img = img.crop((left, 0, min(w, left + new_w), h))
                elif w / h < target:
                    new_h = max(1, int(round(w / target)))
                    top = max(0, (h - new_h) // 2)
                    img = img.crop((0, top, w, min(h, top + new_h)))
            img.thumbnail((THUMB_PX, THUMB_PX))
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=80, optimize=True)
            return out.getvalue()
    except (ImportError, OSError, ValueError):
        return image_bytes


def source_colors(items: list[dict]) -> dict[str, str]:
    """Stable color per source section, assigned in order of first appearance."""
    colors: dict[str, str] = {}
    for item in items:
        source = str(item.get("source") or "")
        if source not in colors:
            colors[source] = SOURCE_COLORS[len(colors) % len(SOURCE_COLORS)]
    return colors


def _chip(paragraph, text: str, fill: str, *, size_pt: float = 9) -> None:
    """Small filled label, e.g. the source name in the index."""
    run = paragraph.add_run(f" {text.upper()} ")
    _set_run_font(run, BODY_FONT, size_pt, NAVY, bold=True)
    _shade_run(run, fill)


def _story_banner(doc: Document, item: dict, number: int, color: str) -> None:
    """Navy header: colored rail, big story number, source kicker, title, BLUF."""
    table = doc.add_table(rows=1, cols=3)
    _prepare_table(table, [RAIL, NUMBER_COL, PAGE_INNER - RAIL - NUMBER_COL])
    rail, num, main = table.rows[0].cells
    _shade_cell(rail, color)
    _shade_cell(num, NAVY_HEX)
    _shade_cell(main, NAVY_HEX)
    _cell_margins(rail, top=40, bottom=40, left=0, right=0)
    _cell_margins(num, top=110, bottom=90, left=150, right=0)
    _cell_margins(main, top=110, bottom=100, left=100, right=160)
    _valign(rail, "center")
    _valign(num, "top")
    _valign(main, "top")
    figure = num.paragraphs[0]
    _space(figure, before=0, after=0)
    _keep_heading(figure)
    _set_run_font(figure.add_run(f"{number:02d}"), TITLE_FONT, 26, RGBColor.from_string(color), bold=True)
    lines = [
        ((item.get("source") or "").upper(), BODY_FONT, 11, RGBColor.from_string(color), True),
        (item.get("action_title") or "", TITLE_FONT, 18, WHITE, True),
        (item.get("bluf") or "", BODY_FONT, 15, BLUF_RGB, False),
    ]
    first = True
    for text, font, size, rgb, bold in lines:
        if not text:
            continue
        paragraph = main.paragraphs[0] if first else main.add_paragraph()
        first = False
        _space(paragraph, before=0, after=3)
        _keep_heading(paragraph)
        _set_run_font(paragraph.add_run(text), font, size, rgb, bold=bold)
    _cant_split_row(table.rows[0])


def _shade_paragraph(paragraph, fill: str) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    for child in list(p_pr):
        if child.tag == qn("w:shd"):
            p_pr.remove(child)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    p_pr.append(shd)


def _page_break(doc: Document) -> None:
    """One story per page, so a banner never sits alone at the foot of a page.

    A 1 pt paragraph with page-break-before, not a break run: when the previous
    story fills its page exactly, a break run spills onto a blank page.
    """
    gap = doc.add_paragraph()
    _space(gap, before=0, after=0)
    gap.paragraph_format.line_spacing = Pt(1)
    gap.paragraph_format.page_break_before = True
    _shade_paragraph(gap, INK)
    _set_run_font(gap.add_run(" "), BODY_FONT, 1, BODY)


def _photo_band(doc: Document, image_bytes: bytes) -> None:
    """Full-width photo under the title. Side-by-side columns are too narrow on a phone."""
    table = doc.add_table(rows=1, cols=1)
    _prepare_table(table, [PAGE_INNER])
    cell = table.rows[0].cells[0]
    _shade_cell(cell, PHOTO_WELL)
    _cell_margins(cell, top=80, bottom=80, left=80, right=80)
    _valign(cell, "center")
    picture = cell.paragraphs[0]
    picture.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _space(picture, before=0, after=0)
    try:
        picture.add_run().add_picture(io.BytesIO(_thumbnail(image_bytes)), width=Inches(THUMB_IN))
    except Exception as exc:
        print(f"[cleaned-brief] could not embed picture ({type(exc).__name__})")


def _card(
    doc: Document,
    lines: list[tuple[str, str, float, RGBColor, bool, bool]],
    *,
    fill: str,
    accent: str,
    shaded: list[str],
    accent_state: dict,
    label_rule: bool = False,
    callout: bool = False,
    left: int = 140,
    keep_last: bool = False,
) -> None:
    """Shaded card with one table row per line.

    Word will not break a single tall row across pages when it holds keep-with-next
    labels, so a one-row card jumps to the next page and leaves the banner alone.
    One row per line lets the card flow; labels still keep with their first bullet.
    """
    lines = [line for line in lines if line[0]]
    if not lines:
        return
    table = doc.add_table(rows=len(lines), cols=1)
    _prepare_table(table, [PAGE_INNER])
    last = len(lines) - 1
    for idx, line in enumerate(lines):
        row = table.rows[idx]
        cell = row.cells[0]
        if idx:
            _cell_width(cell, PAGE_INNER)
        _shade_cell(cell, fill)
        _cell_margins(cell, top=120 if idx == 0 else 20, bottom=110 if idx == last else 20, left=left, right=140)
        _valign(cell, "top")
        _cant_split_row(row)
        if callout:
            _callout_border(cell, top=idx == 0, bottom=idx == last)
        _add_marked_lines(
            cell, [line], accent=accent, shaded=shaded, accent_state=accent_state,
            label_rule=label_rule, bullet_hex=FLASH,
        )
        if keep_last and idx == last:
            # Keep the final line with the Source/Watch row, so that row is never alone on a page.
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.keep_with_next = True


def _render_item(doc: Document, item: dict, number: int = 1, color: str = ACCENT) -> None:
    accent = item.get("accent_phrase") or ""
    shaded = list(item.get("shaded_phrases") or [])
    accent_state = {"used": False}
    _story_banner(doc, item, number, color)
    image_bytes = item.get("image_bytes")
    if image_bytes:
        _photo_band(doc, image_bytes)

    lines: list[tuple[str, str, float, RGBColor, bool, bool]] = []
    if item.get("key_facts"):
        lines.extend(_bullet_lines("KEY FACTS", item["key_facts"], allow_accent=True))
    if item.get("drivers"):
        lines.extend(_bullet_lines("DRIVERS AND CONSTRAINTS", item["drivers"], allow_accent=False))
    if not lines:
        lines.append((item.get("bluf") or "", BODY_FONT, 16, BODY, False, False))
    _card(
        doc, lines, fill=CARD, accent=accent, shaded=shaded, accent_state=accent_state,
        label_rule=True, left=140,
    )

    so_lines = [("⚡ SO WHAT", BODY_FONT, 14, FLASH_RGB, True, False)]
    so_lines.extend(
        (f"•  {row}", BODY_FONT, 16, BODY, False, True) for row in (item.get("so_what") or []) if row
    )
    _card(
        doc, so_lines, fill=SO_WHAT_HEX, accent=accent, shaded=shaded, accent_state=accent_state,
        callout=True, left=160, keep_last=True,
    )

    bits: list[tuple[str, RGBColor, bool]] = []
    if item.get("confidence"):
        bits.append((item["confidence"], MUTED, False))
    if item.get("watch"):
        bits.append(("Watch: " + "   ·   ".join(item["watch"]), WHITE, False))
    if item.get("source"):
        bits.append((f"Source: {item['source']}", MUTED, True))
    if not bits:
        return
    meta = doc.add_table(rows=1, cols=1)
    _prepare_table(meta, [PAGE_INNER])
    meta_cell = meta.rows[0].cells[0]
    _shade_cell(meta_cell, INK)
    _cell_margins(meta_cell, top=60, bottom=80, left=140, right=120)
    foot = meta_cell.paragraphs[0]
    foot.clear()
    _space(foot, before=0, after=0)
    for idx, (text, color, italic) in enumerate(bits):
        if idx:
            sep = foot.add_run("    ")
            _set_run_font(sep, BODY_FONT, 12, MUTED)
        run = foot.add_run(text)
        _set_run_font(run, BODY_FONT, 12, color)
        run.italic = italic


def _cover_band(doc: Document, fill: str):
    table = doc.add_table(rows=1, cols=1)
    _prepare_table(table, [PAGE_INNER])
    cell = table.rows[0].cells[0]
    _shade_cell(cell, fill)
    _cell_margins(cell, top=100, bottom=80, left=140, right=120)
    _valign(cell, "center")
    paragraph = cell.paragraphs[0]
    paragraph.clear()
    return cell, paragraph


def render_docx(deck: dict, date_iso: str, path: Path) -> Path:
    doc = Document()
    _set_dark_page(doc)
    section = doc.sections[0]
    section.page_width = Inches(PAGE_WIDTH)
    section.page_height = Inches(11)
    section.left_margin = Inches(PAGE_MARGIN_X)
    section.right_margin = Inches(PAGE_MARGIN_X)
    section.top_margin = Inches(0.32)
    section.bottom_margin = Inches(0.36)
    normal = doc.styles["Normal"]
    normal.font.name = BODY_FONT
    normal.font.size = Pt(16)
    normal.font.color.rgb = BODY
    doc.core_properties.title = f"Cleaned brief {date_iso}"
    _clear_body(doc)

    footer = section.footer.paragraphs[0]
    footer.clear()
    _space(footer, before=0, after=0)
    _shade_paragraph(footer, INK)
    mark = footer.add_run("CLEANED BRIEF")
    _set_run_font(mark, BODY_FONT, 10, FLASH_RGB, bold=True)
    date_run = footer.add_run(f"    {date_iso}    ·    page ")
    _set_run_font(date_run, BODY_FONT, 10, MUTED)
    page = OxmlElement("w:fldSimple")
    page.set(qn("w:instr"), "PAGE")
    page_run = OxmlElement("w:r")
    page_rpr = OxmlElement("w:rPr")
    for tag, attr, val in (("w:color", "w:val", "A8BBCC"), ("w:sz", "w:val", "20")):
        el = OxmlElement(tag)
        el.set(qn(attr), val)
        page_rpr.append(el)
    page_run.append(page_rpr)
    page_text = OxmlElement("w:t")
    page_text.text = "1"
    page_run.append(page_text)
    page.append(page_run)
    footer._p.append(page)

    items = deck.get("items") or []
    colors = source_colors(items)
    thought = deck.get("governing_thought") or "Daily brief"
    try:
        weekday = datetime.date.fromisoformat(date_iso).strftime("%A, %d %B %Y")
    except ValueError:
        weekday = date_iso

    _mast, opening = _cover_band(doc, INK)
    _space(opening, before=0, after=2)
    _keep_heading(opening)
    kicker = opening.add_run("THE DAILY BRIEF")
    _set_run_font(kicker, TITLE_FONT, 16, FLASH_RGB, bold=True)
    dot = opening.add_run("   ●   ")
    _set_run_font(dot, BODY_FONT, 12, GOLD_RGB)
    when = opening.add_run(weekday.upper())
    _set_run_font(when, BODY_FONT, 12, GOLD_RGB, bold=True)
    _banner(
        doc,
        [
            ("TODAY'S GOVERNING THOUGHT", BODY_FONT, 11, FLASH_RGB, True),
            (thought, TITLE_FONT, 20 if len(thought) <= 80 else 16, WHITE, True),
            (
                f"{len(items)} stories   ·   {len(colors)} sources   ·   {date_iso}",
                BODY_FONT,
                13,
                BLUF_RGB,
                False,
            ),
        ],
    )
    note = (deck.get("picture_note") or "").strip()
    if note:
        _note_cell, note_p = _cover_band(doc, SHADE)
        _space(note_p, before=0, after=0)
        note_run = note_p.add_run(f"No pictures in this file. {note}")
        _set_run_font(note_run, BODY_FONT, 14, GOLD_RGB, bold=True)
    index = doc.add_table(rows=1 + len(items), cols=1)
    _prepare_table(index, [PAGE_INNER])
    head = index.rows[0].cells[0]
    _shade_cell(head, NAVY_HEX)
    _cell_margins(head, top=100, bottom=60, left=140, right=120)
    label = head.paragraphs[0]
    label.clear()
    _space(label, before=0, after=0)
    _keep_heading(label)
    _label_rule(label)
    _set_run_font(label.add_run("IN THIS BRIEF"), BODY_FONT, 13, FLASH_RGB, bold=True)
    for number, item in enumerate(items, start=1):
        cell = index.rows[number].cells[0]
        _shade_cell(cell, CARD if number % 2 else CARD_ALT)
        _cell_margins(cell, top=70, bottom=70, left=120, right=100)
        _cant_split_row(index.rows[number])
        row = cell.paragraphs[0]
        row.clear()
        _space(row, before=0, after=0)
        source = item.get("source") or ""
        color = colors.get(source, ACCENT)
        num_run = row.add_run(f"{number:02d}  ")
        _set_run_font(num_run, TITLE_FONT, 16, RGBColor.from_string(color), bold=True)
        title_run = row.add_run(item.get("action_title") or "")
        _set_run_font(title_run, TITLE_FONT, 15, WHITE, bold=True)
        if source:
            row.add_run("  ")
            _chip(row, source, color, size_pt=10)
    for number, item in enumerate(items, start=1):
        _page_break(doc)
        _render_item(doc, item, number, colors.get(str(item.get("source") or ""), ACCENT))

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


# Word ExportAsFixedFormat format code for PDF. Quit only a Word instance this script started.
_WORD_PDF_PS1 = r"""
$ErrorActionPreference = "Stop"
$word = $null
$doc = $null
$started = $false
try {
  try {
    $word = [System.Runtime.InteropServices.Marshal]::GetActiveObject("Word.Application")
  } catch {
    $word = New-Object -ComObject Word.Application
    $started = $true
  }
  if ($started) {
    $word.Visible = $false
    $word.DisplayAlerts = 0
  }
  foreach ($name in @("PrintBackgrounds", "PrintBackground")) {
    try { $word.Options.$name = $true } catch {}
  }
  if (Test-Path -LiteralPath $env:CLEANED_PDF) {
    Remove-Item -LiteralPath $env:CLEANED_PDF -Force
  }
  $doc = $word.Documents.Open($env:CLEANED_DOCX, $false, $true, $false)
  $doc.ExportAsFixedFormat($env:CLEANED_PDF, 17)
  $doc.Close($false)
  $doc = $null
} finally {
  if ($null -ne $doc) { try { $doc.Close($false) } catch {} }
  if ($started -and $null -ne $word) { try { $word.Quit() } catch {} }
}
if (-not (Test-Path -LiteralPath $env:CLEANED_PDF)) { exit 1 }
"""


def _find_soffice() -> str | None:
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def _word_to_pdf(docx_path: Path, pdf_path: Path) -> bool:
    """Microsoft Word on Windows. Leaves an already-open Word session running."""
    if sys.platform != "win32":
        return False
    fd, name = tempfile.mkstemp(suffix=".ps1")
    os.close(fd)
    script = Path(name)
    try:
        script.write_text(_WORD_PDF_PS1, encoding="utf-8")
        env = os.environ.copy()
        env["CLEANED_DOCX"] = str(docx_path)
        env["CLEANED_PDF"] = str(pdf_path)
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[cleaned-brief] Word PDF failed ({type(exc).__name__}). Close Word if the docx is open.")
        return False
    finally:
        script.unlink(missing_ok=True)
    if proc.returncode != 0 or not pdf_path.is_file() or pdf_path.stat().st_size == 0:
        detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
        print(f"[cleaned-brief] Word PDF failed: {detail[:300] or 'no pdf written'}. Close Word if the docx is open.")
        return False
    return True


def _soffice_to_pdf(docx_path: Path, pdf_path: Path) -> bool:
    soffice = _find_soffice()
    if not soffice:
        return False
    with tempfile.TemporaryDirectory(prefix="cleaned-pdf-") as tmp:
        profile = Path(tmp) / "profile"
        outdir = Path(tmp) / "out"
        outdir.mkdir()
        cmd = [
            soffice,
            f"-env:UserInstallation={profile.as_uri()}",
            "--headless",
            "--norestore",
            "--convert-to",
            "pdf",
            "--outdir",
            str(outdir),
            str(docx_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"[cleaned-brief] LibreOffice PDF failed ({type(exc).__name__})")
            return False
        made = outdir / f"{docx_path.stem}.pdf"
        if proc.returncode != 0 or not made.is_file() or made.stat().st_size == 0:
            detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
            print(f"[cleaned-brief] LibreOffice PDF failed: {detail[:300] or 'no pdf written'}")
            return False
        pdf_path.write_bytes(made.read_bytes())
    return pdf_path.is_file() and pdf_path.stat().st_size > 0


def docx_to_pdf(docx_path: Path, pdf_path: Path | None = None) -> Path | None:
    """PDF next to the docx. None when neither Word nor LibreOffice can convert."""
    docx_path = Path(docx_path).resolve()
    pdf_path = Path(pdf_path or cleaned_pdf_path(docx_path)).resolve()
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    if _word_to_pdf(docx_path, pdf_path) or _soffice_to_pdf(docx_path, pdf_path):
        print(f"[cleaned-brief] pdf {pdf_path}")
        return pdf_path
    print(
        "[cleaned-brief] PDF conversion unavailable "
        "(needs Microsoft Word on Windows, or LibreOffice). The docx is unchanged."
    )
    return None


def _render_targets(output: Path | None, digest_path: Path, day: str) -> tuple[Path, Path]:
    """(docx path, pdf path). A `-o file.pdf` still renders the docx beside it."""
    if output is None:
        docx_path = cleaned_output_path(digest_path, day)
        return docx_path, cleaned_pdf_path(docx_path)
    if output.suffix.lower() == ".pdf":
        return output.with_suffix(".docx"), output
    return output, cleaned_pdf_path(output)


def run_cleaned_brief(
    digest_path: Path,
    *,
    date_iso: str | None = None,
    output: Path | None = None,
    with_images: bool = True,
) -> Path:
    parsed = parse_digest_docx(digest_path)
    day = date_iso or parsed.date_iso
    corpus = _digest_corpus(parsed)
    if not corpus.strip():
        raise CleanedBriefError(f"Digest has no text to brief: {digest_path}")
    dest, pdf_target = _render_targets(output, digest_path, day)
    # The digest is the brief. A model rewrite was dropping whole videos and
    # inventing items (Delhi garbage on the wrong channel). Optional enrich
    # stays off unless CLEANED_BRIEF_ENRICH=1.
    deck = deck_from_digest(parsed)
    enrich = os.getenv("CLEANED_BRIEF_ENRICH", "").strip().lower() in {"1", "true", "yes"}
    if enrich:
        try:
            raw = openrouter_chat(
                load_prompt(),
                _digest_prompt(parsed, day),
                model=CLEANED_MODEL or "qwen/qwen3.5-flash-02-23",
                max_tokens=8000,
                temperature=0.2,
                json_mode=True,
                reasoning_effort="none",
            )
            extra = normalize_deck(parse_model_json(raw), corpus)
            by_title = {it["action_title"].lower(): it for it in extra.get("items") or []}
            for item in deck["items"]:
                match = by_title.get(item["action_title"].lower())
                if not match:
                    continue
                if match.get("so_what"):
                    item["so_what"] = match["so_what"]
                if match.get("confidence"):
                    item["confidence"] = match["confidence"]
                if match.get("watch"):
                    item["watch"] = match["watch"]
                if match.get("accent_phrase"):
                    item["accent_phrase"] = match["accent_phrase"]
                if match.get("shaded_phrases"):
                    item["shaded_phrases"] = match["shaded_phrases"]
        except (CleanedBriefError, BriefError, LlmError, json.JSONDecodeError, TypeError, ValueError) as e:
            print(f"[cleaned-brief] warning: enrich failed ({e}); digest text kept")
    print(f"[cleaned-brief] {len(deck['items'])} digest items")
    if with_images:
        _attach_images(deck)
        got = sum(1 for it in deck["items"] if it.get("image_bytes"))
        print(f"[cleaned-brief] forge images {got}/{len(deck['items'])}")
    docx_path = render_docx(deck, day, dest)
    return docx_to_pdf(docx_path, pdf_target) or docx_path


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Turn a digest .docx into cleaned-YYYY-MM-DD.pdf.")
    parser.add_argument("docx", type=Path, help="Path to digest_YYYYMMDD.docx")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="PDF path, or a .docx path whose PDF is written beside it",
    )
    parser.add_argument("--date", default=None, metavar="YYYY-MM-DD")
    parser.add_argument("--telegram", action="store_true")
    parser.add_argument("--no-images", action="store_true", help="Skip local Forge images")
    args = parser.parse_args(argv)
    docx = args.docx.expanduser()
    try:
        out = run_cleaned_brief(
            docx,
            date_iso=args.date,
            output=args.output,
            with_images=not args.no_images,
        )
    except (CleanedBriefError, BriefError) as e:
        print(str(e))
        return 1
    print(f"Wrote {out}")
    if args.telegram:
        from yt_summarize import send_telegram_document, telegram_not_configured_hint

        caption = f"Cleaned brief {args.date or out.stem.removeprefix('cleaned-')}"
        if not send_telegram_document(out, caption):
            print(telegram_not_configured_hint())
            return 1
        print(f"Sent Telegram document: {out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
