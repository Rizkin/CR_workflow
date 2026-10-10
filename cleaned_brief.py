#!/usr/bin/env python3
"""Digest .docx → cleaned-YYYY-MM-DD.pptx.

The writing rules live in prompts/daily_brief.txt. This module asks
OpenRouter (Qwen3.5 Flash by default) for JSON, drops proper names that are
not in the digest, draws a navy/accent deck, and optionally places one local
Forge image per item. A failed model call or a down Forge never blocks the
file — Telegram still gets a pptx.
"""

from __future__ import annotations

import io
import json
import os
import re
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

from brief_core import (
    BriefError,
    names_grounded,
    parse_digest_docx,
    strip_metadata_from_text,
)
from forge_client import ensure_forge_running, forge_image
from llm_client import LlmError, openrouter_chat

ROOT = Path(__file__).resolve().parent
PROMPT_PATH = ROOT / "prompts" / "daily_brief.txt"
CLEANED_MODEL = os.getenv("CLEANED_BRIEF_MODEL", "qwen/qwen3.5-flash-02-23").strip()

NAVY = RGBColor(0x05, 0x1C, 0x2C)
ACCENT = "00A3E0"
ACCENT_RGB = RGBColor(0x00, 0xA3, 0xE0)
BODY = RGBColor(0x1C, 0x28, 0x30)
MUTED = RGBColor(0x5C, 0x6B, 0x73)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
SHADE = "E8ECF0"
SO_WHAT_FILL = RGBColor(0xCC, 0xEC, 0xF7)

TITLE_FONT = "Georgia"
BODY_FONT = "Calibri"

SLIDE_W = Inches(13.333)
SLIDE_H = Inches(7.5)

_NUM_RE = re.compile(
    r"(?:\$[\d,.]+(?:-\d[\d,.]*)?(?:/[A-Za-z]+)?|"
    r"\+\$[\d,.]+(?:-\d[\d,.]*)?(?:/[A-Za-z]+)?|"
    r"~?\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?%)"
)


class CleanedBriefError(BriefError):
    pass


def cleaned_output_path(digest_path: Path, date_iso: str) -> Path:
    return digest_path.parent / f"cleaned-{date_iso}.pptx"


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
    """One slide per digest section when the model call or grounding yields nothing."""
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


def _set_run_font(run, name: str, size: Pt, color: RGBColor, *, bold: bool = False) -> None:
    run.font.name = name
    run.font.size = size
    run.font.bold = bold
    run.font.italic = False
    run.font.color.rgb = color
    r_pr = run._r.get_or_add_rPr()
    for tag in ("a:latin", "a:cs", "a:ea"):
        node = r_pr.find(qn(tag))
        if node is None:
            node = r_pr.makeelement(qn(tag), {"typeface": name})
            r_pr.append(node)
        else:
            node.set("typeface", name)


def _highlight_run(run, hex_color: str) -> None:
    r_pr = run._r.get_or_add_rPr()
    for child in list(r_pr):
        if child.tag == qn("a:highlight"):
            r_pr.remove(child)
    highlight = r_pr.makeelement(qn("a:highlight"), {})
    highlight.append(highlight.makeelement(qn("a:srgbClr"), {"val": hex_color}))
    r_pr.append(highlight)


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
    font_size: Pt,
    color: RGBColor,
    bold: bool = False,
    allow_accent: bool = False,
) -> None:
    use_accent = allow_accent and not accent_state["used"]
    for kind, piece in _mark_spans(text, accent, shaded, allow_accent=use_accent):
        run = paragraph.add_run()
        run.text = piece
        run_color = ACCENT_RGB if kind == "accent" else color
        _set_run_font(run, font_name, font_size, run_color, bold=bold or kind == "accent")
        if kind == "accent":
            accent_state["used"] = True
        elif kind == "shade":
            _highlight_run(run, SHADE)


def _white_slide(prs: Presentation):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = WHITE
    return slide


def _rect(slide, left, top, width, height, *, fill: RGBColor, line: RGBColor | None = None, line_pt: float = 0):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, left, top, width, height)
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill
    if line is None:
        shape.line.fill.background()
    else:
        shape.line.color.rgb = line
        shape.line.width = Pt(line_pt)
    shape.shadow.inherit = False
    return shape


def _box(slide, left, top, width, height):
    shape = slide.shapes.add_textbox(left, top, width, height)
    frame = shape.text_frame
    frame.clear()
    frame.word_wrap = True
    frame.auto_size = None
    frame.margin_left = Inches(0.08)
    frame.margin_right = Inches(0.08)
    frame.margin_top = Inches(0.04)
    frame.margin_bottom = Inches(0.04)
    return frame


def _fill_frame(frame, lines: list[tuple[str, dict, bool]], *, accent: str, shaded: list[str], accent_state: dict) -> None:
    first = True
    for text, style, allow_accent in lines:
        if not text:
            continue
        if first:
            paragraph = frame.paragraphs[0]
            paragraph.clear()
            first = False
        else:
            paragraph = frame.add_paragraph()
        paragraph.alignment = PP_ALIGN.LEFT
        paragraph.space_before = Pt(0)
        paragraph.space_after = Pt(3)
        _write_marked(
            paragraph,
            text,
            accent=accent,
            shaded=shaded,
            accent_state=accent_state,
            font_name=style["font"],
            font_size=style["size"],
            color=style["color"],
            bold=style.get("bold", False),
            allow_accent=allow_accent,
        )


def _label_style(*, color: RGBColor | None = None) -> dict:
    return {"font": BODY_FONT, "size": Pt(12), "color": color or NAVY, "bold": True}


def _body_style(*, color: RGBColor | None = None) -> dict:
    return {"font": BODY_FONT, "size": Pt(13), "color": color or BODY, "bold": False}


def _attach_images(deck: dict) -> None:
    status = ensure_forge_running(unload=False)
    print(f"[forge] {status}")
    lowered = status.lower()
    if "unavailable" in lowered or "did not answer" in lowered:
        return
    for item in deck["items"]:
        png = forge_image(item.get("action_title") or "")
        item["image_bytes"] = png


def render_pptx(deck: dict, date_iso: str, path: Path) -> Path:
    prs = Presentation()
    prs.slide_width = SLIDE_W
    prs.slide_height = SLIDE_H
    prs.core_properties.title = f"Cleaned brief {date_iso}"
    margin = Inches(0.55)
    rail_w = Inches(0.12)

    cover = _white_slide(prs)
    _rect(cover, Inches(0), Inches(0), SLIDE_W, Inches(2.4), fill=NAVY)
    _rect(cover, Inches(0), Inches(0), rail_w, SLIDE_H, fill=ACCENT_RGB)
    cover_frame = _box(cover, margin, Inches(0.45), SLIDE_W - margin * 2, Inches(1.7))
    cover_lines = [
        (date_iso, {"font": BODY_FONT, "size": Pt(14), "color": WHITE, "bold": False}, False),
        (
            deck["governing_thought"],
            {"font": TITLE_FONT, "size": Pt(28), "color": WHITE, "bold": True},
            False,
        ),
    ]
    _fill_frame(cover_frame, cover_lines, accent="", shaded=[], accent_state={"used": False})
    list_frame = _box(cover, margin, Inches(2.7), SLIDE_W - margin * 2, Inches(4.4))
    headlines = [
        (item["action_title"], {"font": BODY_FONT, "size": Pt(16), "color": NAVY, "bold": False}, False)
        for item in deck["items"]
    ]
    _fill_frame(list_frame, headlines, accent="", shaded=[], accent_state={"used": False})

    pages: list[dict] = []
    for item in deck["items"]:
        facts = list(item.get("key_facts") or [])
        chunks = [facts[i : i + 4] for i in range(0, len(facts), 4)] or [[]]
        for idx, chunk in enumerate(chunks):
            page = dict(item)
            page["key_facts"] = chunk
            page["part"] = idx + 1
            page["parts"] = len(chunks)
            if idx > 0:
                page["drivers"] = []
                page["so_what"] = []
                page["confidence"] = ""
                page["watch"] = []
                page["image_bytes"] = None
            pages.append(page)

    for item in pages:
        slide = _white_slide(prs)
        _rect(slide, Inches(0), Inches(0), rail_w, SLIDE_H, fill=ACCENT_RGB)
        _rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(1.85), fill=NAVY)
        accent = item["accent_phrase"]
        shaded = item["shaded_phrases"]
        accent_state = {"used": False}
        image_bytes = item.get("image_bytes")
        text_right = SLIDE_W - margin
        img_left = None
        if image_bytes:
            img_w = Inches(3.4)
            img_left = SLIDE_W - margin - img_w
            text_right = img_left - Inches(0.2)
        text_width = text_right - margin

        title_size = Pt(18) if len(item["action_title"].split()) > 14 else Pt(22)
        title_text = item["action_title"]
        if item.get("parts", 1) > 1:
            title_text = f"{title_text}  ({item['part']}/{item['parts']})"
        title_frame = _box(slide, margin, Inches(0.18), text_width, Inches(1.05))
        _fill_frame(
            title_frame,
            [(title_text, {"font": TITLE_FONT, "size": title_size, "color": WHITE, "bold": True}, False)],
            accent=accent,
            shaded=shaded,
            accent_state=accent_state,
        )
        bluf_frame = _box(slide, margin, Inches(1.15), text_width, Inches(0.55))
        _fill_frame(
            bluf_frame,
            [(item["bluf"], {"font": BODY_FONT, "size": Pt(14), "color": WHITE, "bold": False}, False)],
            accent=accent,
            shaded=shaded,
            accent_state=accent_state,
        )

        if image_bytes and img_left is not None:
            try:
                slide.shapes.add_picture(
                    io.BytesIO(image_bytes),
                    img_left,
                    Inches(2.05),
                    width=Inches(3.4),
                    height=Inches(3.4),
                )
            except Exception:
                image_bytes = None
                text_width = SLIDE_W - margin * 2

        gap = Inches(0.2)
        drivers_on = bool(item.get("drivers"))
        col_w = (text_width - gap) / 2 if drivers_on else text_width
        facts = _box(slide, margin, Inches(2.05), col_w, Inches(2.35))
        fact_lines = [("Key facts", _label_style(), False)]
        fact_lines.extend((f"• {line}", _body_style(), False) for line in item["key_facts"])
        _fill_frame(facts, fact_lines, accent=accent, shaded=shaded, accent_state=accent_state)
        if drivers_on:
            drivers = _box(slide, margin + col_w + gap, Inches(2.05), col_w, Inches(2.35))
            driver_lines = [("Drivers and constraints", _label_style(), False)]
            driver_lines.extend((f"• {line}", _body_style(), False) for line in item["drivers"])
            _fill_frame(drivers, driver_lines, accent=accent, shaded=shaded, accent_state=accent_state)

        box_top = Inches(4.55)
        box_height = Inches(1.5)
        so_width = text_width if image_bytes else SLIDE_W - margin * 2
        shape = _rect(
            slide,
            margin,
            box_top,
            so_width,
            box_height,
            fill=SO_WHAT_FILL,
            line=ACCENT_RGB,
            line_pt=2.0,
        )
        so_frame = shape.text_frame
        so_frame.clear()
        so_frame.word_wrap = True
        so_frame.auto_size = None
        so_frame.margin_left = Inches(0.14)
        so_frame.margin_right = Inches(0.12)
        so_frame.margin_top = Inches(0.06)
        so_frame.margin_bottom = Inches(0.04)
        so_frame.vertical_anchor = MSO_ANCHOR.TOP
        so_lines = [("So what", _label_style(color=NAVY), False)]
        so_lines.extend((f"• {line}", _body_style(), True) for line in item["so_what"])
        _fill_frame(so_frame, so_lines, accent=accent, shaded=shaded, accent_state=accent_state)

        foot = _box(slide, margin, Inches(6.2), SLIDE_W - margin * 2, Inches(1.1))
        foot_lines = []
        if item["confidence"]:
            foot_lines.append(
                (item["confidence"], {"font": BODY_FONT, "size": Pt(12), "color": MUTED, "bold": False}, False)
            )
        if item["watch"]:
            foot_lines.append(
                (
                    "Watch: " + "  ·  ".join(item["watch"]),
                    {"font": BODY_FONT, "size": Pt(12), "color": NAVY, "bold": False},
                    False,
                )
            )
        if item["source"]:
            foot_lines.append(
                (
                    f"Source: {item['source']}",
                    {"font": BODY_FONT, "size": Pt(11), "color": MUTED, "bold": False},
                    False,
                )
            )
        _fill_frame(foot, foot_lines, accent=accent, shaded=shaded, accent_state=accent_state)

    path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(path))
    return path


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
    dest = output or cleaned_output_path(digest_path, day)
    # The digest is the deck. A model rewrite was dropping whole videos and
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
    return render_pptx(deck, day, dest)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Turn a digest .docx into cleaned-YYYY-MM-DD.pptx.")
    parser.add_argument("docx", type=Path, help="Path to digest_YYYYMMDD.docx")
    parser.add_argument("-o", "--output", type=Path, default=None)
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
