"""Daily Digest → Analyst Brief helpers (parse, LLM, render).

Input: digest_YYYYMMDD.docx (H2 source sections + exec-summary TL;DR).
Output markdown is assembled in code from structured JSON — never from a
free-form LLM essay. The delivered file is Word (analyst-brief-YYYY-MM-DD.docx).
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from llm_client import LlmError, LlmRateLimitError, chat as llm_chat, default_model

load_dotenv()

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-5.5").strip()
DEFAULT_MODEL = default_model()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


MAX_RETRIES = max(0, _env_int("MAX_RETRIES", 5))
REQUEST_DELAY_SECONDS = max(0.0, _env_float("REQUEST_DELAY_SECONDS", 1.0))

DESKS: list[tuple[str, str, str]] = [
    ("geo", "Geopolitics & Security", "geo"),
    ("commodities", "Commodities & Metals", "commodities"),
    ("india", "India Macro & Domestic", "india"),
    ("markets", "Markets", "markets"),
    ("cross-cutting", "Other / Cross-Cutting", "cross-cutting"),
]
DESK_IDS = {row[0] for row in DESKS}
DESK_HEADING = {row[0]: row[1] for row in DESKS}
DESK_TAG = {row[0]: row[2] for row in DESKS}

ASSET_CLASSES = {
    "rates-fi",
    "rates",
    "fx",
    "equity",
    "equities",
    "credit",
    "commodities",
    "ag-commodities",
    "energy",
    "metals",
    "crypto",
    "vol",
    "none",
}

REGIONS = ["US", "EU", "CN", "IN", "JP", "EM", "global", "none"]
ASSETS = ["rates", "fx", "equity", "credit", "commodities", "crypto", "vol", "none"]

SEGMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source": {"type": "string"},
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["source", "title", "url", "text"],
            },
        }
    },
    "required": ["items"],
}

ENRICH_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "bullets": {"type": "array", "items": {"type": "string"}},
        "implication": {"type": "string"},
        "region": {"type": "string", "enum": REGIONS},
        "asset_class": {"type": "string", "enum": ASSETS},
        "catalysts": {"type": "array", "items": {"type": "string"}},
        "source": {"type": "string"},
        "title": {"type": "string"},
        "url": {"type": "string"},
    },
    "required": [
        "headline",
        "bullets",
        "implication",
        "region",
        "asset_class",
        "catalysts",
        "source",
        "title",
        "url",
    ],
}

SYNTH_SCHEMA = {
    "type": "object",
    "properties": {
        "bluf": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 3,
            "maxItems": 5,
        },
        "watch_ahead": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["bluf", "watch_ahead"],
}
CONVICTION_RANK = {"high": 0, "med": 1, "low": 2}

# Generous caps so rendering stays tidy without stripping source facts.
HEADLINE_MAX_WORDS = 40
BULLET_MAX_WORDS = 80
IMPLICATION_MAX_WORDS = 160
BLUF_MAX_WORDS = 48
MAX_BULLETS = 16

_DIGEST_FNAME = re.compile(r"digest_(\d{8})", re.I)
_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S | re.I)
_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_YMD = re.compile(r"\b(\d{8})\b")
_BOILERPLATE = re.compile(
    r"^(channel briefings?|daily analyst debrief|executive summary|"
    r"source:\s*youtube summarizer.*|"
    # Per-video metadata lines from the summarizer prompt. If the digest LLM
    # echoes one, it must never become a brief item of its own.
    r"\**\s*(tags|entities|title|url|id)\s*\**\s*:.*|"
    r"(?:https?://)?(?:www\.)?(?:youtu\.be/|youtube\.com/)\S+|"
    r"\d+\s+channels?\b.*)$",
    re.I,
)
_WS = re.compile(r"\s+")
_BOLD_ONLY_LINE = re.compile(r"^\*\*(.+?)\*\*\s*$")
_BOLD_LEADIN = re.compile(r"^\*\*(.+?)\*\*\s*:?\s*(.*)$", re.S)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9“\"'(])")
# Whole-line SOURCE: labels from the digest notes / a model that ignored ##.
_SOURCE_SECTION_LINE = re.compile(
    r"^\*{0,2}\s*SOURCE\s*:\s*\*{0,2}\s*(.+?)\s*\*{0,2}\s*$",
    re.I,
)
_META_LABEL_LINE = re.compile(
    r"^\*{0,2}\s*(TITLE|URL|ID|SOURCE)\s*\*{0,2}\s*:\s*.*$",
    re.I,
)
_YT_URL = re.compile(
    r"https?://(?:www\.)?(?:youtube\.com/\S+|youtu\.be/\S+)",
    re.I,
)
_YT_URL_LINE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:youtu\.be/|youtube\.com/)\S+\s*$",
    re.I,
)
_VIDEO_ID_ONLY = re.compile(r"^[A-Za-z0-9_-]{11}$")
_EXPLAINER_VERB = re.compile(
    r"\b(provides|offers|presents|gives|covers|discusses|explores|"
    r"examines|delivers|features|shares|reviews|walks\s+through|"
    r"is\s+a\s+(?:youtube\s+)?(?:channel|show|podcast)|"
    r"is\s+the\s+source)\b",
    re.I,
)
_GENERIC_EXPLAINER = re.compile(
    r"(?i)(?:provides|offers|presents|gives)\s+(?:a\s+)?(?:comprehensive\s+)?overview\b"
    r"|video\s+content\s+from\b"
    r"|this\s+(?:youtube\s+)?(?:channel|show|podcast)\b"
)
_CHANNEL_ABOUT = re.compile(
    r"(?i)\b(?:"
    r"investment strategy|portfolio performance|"
    r"the (?:firm|company|channel|show) (?:focuses|provides|offers|covers|emphasizes|reviews)|"
    r"video content from"
    r")\b"
)


class BriefError(Exception):
    """Expected, user-facing failure."""


class RateLimitError(BriefError):
    """HTTP 429 still failing after retries."""


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def safe_print(msg: str = "", *, file=None) -> None:
    stream = sys.stderr if file is sys.stderr else (file or sys.stdout)
    try:
        print(msg, file=stream, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        fallback = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(fallback, file=stream, flush=True)


def log(msg: str) -> None:
    safe_print(f"[analyst-brief] {msg}")


# --------------------------------- parse ------------------------------------ #


def iter_block_items(doc: Document):
    """Yield paragraphs and tables in document order."""
    body = doc.element.body
    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, doc)
        elif child.tag == qn("w:tbl"):
            yield Table(child, doc)


def heading_level(para: Paragraph) -> int | None:
    style = para.style
    if style is not None and style.name:
        m = re.match(r"Heading\s+(\d+)$", style.name, re.I)
        if m:
            return int(m.group(1))
    pPr = para._p.pPr
    if pPr is not None and pPr.outlineLvl is not None:
        try:
            return int(pPr.outlineLvl.val) + 1
        except (TypeError, ValueError):
            return None
    return None


def para_raw(para: Paragraph) -> str:
    """Paragraph text with bold runs wrapped in ** ** so lead-ins stay visible."""
    chunks: list[str] = []
    for run in para.runs:
        text = run.text or ""
        if not text:
            continue
        if run.bold:
            chunks.append(f"**{text}**")
        else:
            chunks.append(text)
    raw = "".join(chunks).strip()
    return raw or (para.text or "").strip()


def table_plain(table: Table) -> str:
    lines: list[str] = []
    for row in table.rows:
        for cell in row.cells:
            t = (cell.text or "").strip()
            if t:
                lines.append(t)
    return "\n".join(lines).strip()


def _try_parse_date_fragment(text: str) -> str | None:
    """Return YYYY-MM-DD if a calendar date can be read from text."""
    if not text:
        return None
    m = _ISO_DATE.search(text)
    if m:
        try:
            datetime.strptime(m.group(1), "%Y-%m-%d")
            return m.group(1)
        except ValueError:
            pass
    cleaned = text.replace("\u00b7", " ").replace("·", " ")
    cleaned = re.sub(r"\b(UTC|IST)\b", " ", cleaned, flags=re.I)
    cleaned = _WS.sub(" ", cleaned).strip()
    for fmt, pattern in (
        ("%d %B %Y", r"\b(\d{1,2} [A-Za-z]+ \d{4})\b"),
        ("%d %b %Y", r"\b(\d{1,2} [A-Za-z]{3} \d{4})\b"),
        ("%B %d, %Y", r"\b([A-Za-z]+ \d{1,2}, \d{4})\b"),
        ("%b %d, %Y", r"\b([A-Za-z]{3} \d{1,2}, \d{4})\b"),
        ("%B %d %Y", r"\b([A-Za-z]+ \d{1,2} \d{4})\b"),
    ):
        m = re.search(pattern, cleaned)
        if not m:
            continue
        try:
            return datetime.strptime(m.group(1), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    m = _YMD.search(text.replace("-", ""))
    if m:
        raw = m.group(1)
        try:
            return datetime.strptime(raw, "%Y%m%d").strftime("%Y-%m-%d")
        except ValueError:
            return None
    return None


def date_from_filename(path: Path) -> str | None:
    m = _DIGEST_FNAME.search(path.name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def iso_to_ymd(iso: str) -> str:
    return iso.replace("-", "")


@dataclass
class DigestSection:
    name: str
    raw_text: str


@dataclass
class ParsedDigest:
    date_iso: str
    tldr: str
    sections: list[DigestSection]
    source_path: Path


def source_section_name(text: str) -> str | None:
    """If *text* is a SOURCE: label, return the source name; else None.

    Accepts ``SOURCE: Foo``, ``**SOURCE:** Foo``, and ``**SOURCE: Foo**``.
    Does not invent a name when the label is empty.
    """
    if not text or not str(text).strip():
        return None
    m = _SOURCE_SECTION_LINE.match(str(text).strip())
    if not m:
        return None
    name = m.group(1).strip().strip("*").strip()
    return name or None


def looks_like_video_id(text: str) -> bool:
    """True for an 11-char YouTube id (letters and digits), not an English word."""
    t = (text or "").strip()
    if not _VIDEO_ID_ONLY.match(t):
        return False
    return any(c.isdigit() for c in t) and any(c.isalpha() for c in t)


def is_metadata_line(text: str) -> bool:
    """TITLE:/URL:/ID:/SOURCE: headers, bare YouTube URLs, or a lone video id."""
    t = (text or "").strip().strip("*").strip()
    t = t.lstrip("- ").strip()
    if not t:
        return False
    if _META_LABEL_LINE.match(t):
        return True
    if _YT_URL_LINE.match(t):
        return True
    return looks_like_video_id(t)


def strip_youtube_urls(text: str) -> str:
    cleaned = _YT_URL.sub("", text or "")
    return _WS.sub(" ", cleaned).strip()


def is_source_explainer(text: str, source: str = "") -> bool:
    """True when the sentence describes the channel/show rather than a market fact."""
    t = (text or "").strip().strip("*").strip().lstrip("- ").strip()
    if not t:
        return False
    if is_metadata_line(t):
        return True
    if _GENERIC_EXPLAINER.search(t) or _CHANNEL_ABOUT.search(t):
        return True
    src = (source or "").strip()
    if src and t.lower().rstrip(".!?:") == src.lower():
        return True
    if src:
        if re.match(rf"(?i)^(?:the\s+)?{re.escape(src)}\b", t) and _EXPLAINER_VERB.search(t):
            return True
        if re.search(rf"(?i)\b{re.escape(src)}\s+is\s+the\s+source\b", t):
            return True
    return False


def drop_explainer_sentences(text: str, source: str = "") -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    parts = _SENTENCE_SPLIT.split(raw)
    if len(parts) <= 1:
        return "" if is_source_explainer(raw, source) or is_metadata_line(raw) else raw
    kept = [
        p.strip()
        for p in parts
        if p.strip() and not is_source_explainer(p, source) and not is_metadata_line(p)
    ]
    return " ".join(kept)


def scrub_brief_line(text: str, source: str = "") -> str:
    """Drop metadata headers, YouTube links, and channel-explainer sentences."""
    t = (text or "").strip().lstrip("- ").strip()
    if not t or is_metadata_line(t):
        return ""
    t = strip_youtube_urls(t)
    t = drop_explainer_sentences(t, source)
    t = t.strip()
    if not t or is_metadata_line(t) or is_source_explainer(t, source):
        return ""
    return t


def scrub_brief_lines(lines: list[str], sources: list[str] | None = None) -> list[str]:
    names = [s for s in (sources or []) if s and str(s).strip()]
    out: list[str] = []
    for line in lines:
        cleaned = scrub_brief_line(str(line), "")
        if not cleaned:
            continue
        if any(is_source_explainer(cleaned, s) for s in names):
            continue
        if any(cleaned.lower().rstrip(".!?") == s.lower() for s in names):
            continue
        out.append(cleaned)
    return out


def strip_metadata_from_text(text: str) -> str:
    kept: list[str] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            kept.append("")
            continue
        if is_metadata_line(s) or _BOILERPLATE.match(s):
            continue
        cleaned = strip_youtube_urls(line)
        if cleaned.strip():
            kept.append(cleaned)
    return "\n".join(kept).strip()


def parse_digest_docx(path: Path) -> ParsedDigest:
    """Read date, TL;DR, and every H2 source section from a digest .docx."""
    path = path.expanduser()
    if not path.is_file():
        raise BriefError(f"Digest not found: {path}")
    doc = Document(str(path))
    date_iso = None
    tldr = ""
    sections: list[DigestSection] = []
    current_name: str | None = None
    current_parts: list[str] = []

    def flush() -> None:
        nonlocal current_name, current_parts
        if current_name is None:
            current_parts = []
            return
        body = "\n\n".join(p for p in current_parts if p.strip()).strip()
        if not body:
            log(f"Skipping empty/malformed section: {current_name}")
        else:
            sections.append(DigestSection(name=current_name.strip(), raw_text=body))
        current_name = None
        current_parts = []

    for block in iter_block_items(doc):
        if isinstance(block, Table):
            plain = table_plain(block)
            upper = plain.upper()
            if date_iso is None:
                date_iso = _try_parse_date_fragment(plain)
            if (not tldr) and (
                "EXECUTIVE SUMMARY" in upper or upper.startswith("TL;DR") or "TL;DR:" in upper
            ):
                tldr = _tldr_from_table_text(plain)
            continue

        text = para_raw(block)
        if not text:
            continue
        level = heading_level(block)
        if date_iso is None:
            date_iso = _try_parse_date_fragment(block.text or "")

        if level == 1:
            continue
        if level == 2:
            flush()
            name = re.sub(r"^\*+|\*+$", "", (block.text or "").strip()).strip()
            sourced = source_section_name(name)
            if sourced:
                name = sourced
            if not name:
                log("Skipping empty/malformed section: (blank H2)")
                current_name = None
                current_parts = []
                continue
            current_name = name
            current_parts = []
            continue

        sourced = source_section_name(text) or source_section_name(block.text or "")
        if sourced:
            flush()
            current_name = sourced
            current_parts = []
            continue

        plain_text = (block.text or "").strip()
        if _BOILERPLATE.match(plain_text):
            continue
        tldr_m = re.match(r"^\**\s*TL;DR\s*:?\s*\**(.*)$", text, re.I | re.S)
        if tldr_m and current_name is None:
            rest = tldr_m.group(1).strip().strip("*").strip()
            if rest and not tldr:
                tldr = rest
            continue
        if current_name is not None:
            current_parts.append(text)

    flush()

    if date_iso is None:
        date_iso = date_from_filename(path)
    if date_iso is None:
        raise BriefError(
            f"Could not read a date from the document heading or filename {path.name}"
        )
    if not sections:
        log("Warning: no H2 / SOURCE: source sections found in digest")
    else:
        names = ", ".join(s.name for s in sections)
        log(f"Source sections ({len(sections)}): {names}")
    return ParsedDigest(date_iso=date_iso, tldr=tldr.strip(), sections=sections, source_path=path)


def _tldr_from_table_text(plain: str) -> str:
    lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
    if not lines:
        return ""
    if lines[0].upper() in {"EXECUTIVE SUMMARY", "TL;DR", "TL;DR:"}:
        return " ".join(lines[1:]).strip()
    joined = " ".join(lines)
    m = re.match(r"^(?:EXECUTIVE SUMMARY|TL;DR)\s*:?\s*(.*)$", joined, re.I | re.S)
    if m:
        return m.group(1).strip()
    return joined


# ---------------------------------- llm ------------------------------------- #


def _is_rate_limited(response: requests.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code == 503:
        body = (response.text or "").lower()
        return "rate" in body or "too many" in body or "retry" in body
    try:
        data = response.json()
    except ValueError:
        return False
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        code = err.get("code")
        msg = str(err.get("message", "")).lower()
        if code == 429 or "rate" in msg or "too many" in msg:
            return True
    elif err is not None and "rate" in str(err).lower():
        return True
    return False


def _backoff_seconds(attempt: int, response: requests.Response | None = None) -> float:
    cap = 90.0
    if response is not None:
        header = response.headers.get("Retry-After")
        if header:
            try:
                return min(cap, max(1.0, float(header.strip())))
            except ValueError:
                pass
    exp = min(cap, 2.0 * (2 ** attempt))
    jitter = random.uniform(0.0, 1.0 + exp * 0.25)
    return exp + jitter


def _sleep_backoff(what: str, attempt: int, response: requests.Response | None = None) -> None:
    wait = _backoff_seconds(attempt, response)
    if response is not None:
        log(
            f"{what}: rate-limited (HTTP {response.status_code}), "
            f"retry {attempt + 1}/{MAX_RETRIES} in {wait:.1f}s"
        )
    else:
        log(f"{what}: request error, retry {attempt + 1}/{MAX_RETRIES} in {wait:.1f}s")
    time.sleep(wait)


def openrouter_chat(
    system: str,
    user: str,
    model: str,
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
    json_mode: bool = True,
    format: dict | str | None = None,
) -> str:
    """Chat completion with 429 backoff. Never logs secrets. Ollama by default."""
    try:
        text = llm_chat(
            system,
            user,
            model,
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            format=format,
        )
    except LlmRateLimitError as e:
        raise RateLimitError(str(e)) from e
    except LlmError as e:
        raise BriefError(str(e)) from e
    if REQUEST_DELAY_SECONDS:
        time.sleep(REQUEST_DELAY_SECONDS)
    return text


def parse_json_object(text: str) -> dict:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("empty model output")
    fenced = _JSON_FENCE.search(raw)
    if fenced:
        raw = fenced.group(1).strip()
    decoder = json.JSONDecoder()
    for i, ch in enumerate(raw):
        if ch == "{":
            obj, _ = decoder.raw_decode(raw[i:])
            if isinstance(obj, dict):
                return obj
            break
        if ch == "[":
            arr, _ = decoder.raw_decode(raw[i:])
            if isinstance(arr, list):
                return {"items": arr}
            break
    raise ValueError("no JSON object in model output")


SEGMENT_SYSTEM = """Split the digest into discrete items. One item per video. Use only the text given.

- source: the section heading, copied exactly.
- title: the video title if present, otherwise an empty string.
- url: the URL or ID if present, otherwise an empty string.
- text: that section's facts, compressed. No new claims. Never copy TITLE, URL, ID, or SOURCE lines. Never describe the channel or show.
- Never write "X provides an overview..." or any channel explainer.
- Never merge two sources into one item. Never invent an item."""

ENRICH_SYSTEM = """Turn one item into a morning-note object. Use only item.text.

- headline: one sentence about a market, policy, or geopolitical fact. No hype. Never a title, URL, video ID, or channel explainer such as "X provides an overview...".
- bullets: 2-4 facts copied or compressed from the content. Do not mention the channel or source.
- implication: one sentence, only if the speaker stated a market or policy consequence. Otherwise the single word: none. Never infer one.
- region: only if a region is named in the text, otherwise: none
- asset_class: only if named, or obvious from a ticker or asset in the text, otherwise: none
- catalysts: dated events already present in the text, otherwise an empty list.
- Copy source, title and url from the item unchanged (render will drop them; they must not appear in headline or bullets).
- Never attach a year to a date unless that year appears in the text."""

SYNTH_SYSTEM = """Rank a morning BLUF from enriched items. Use only the items. Never invent a fact, number or date.

bluf
- 3 to 5 bullets, most material first, not source order.
- Content-only ranked reads. No title, URL, video ID, channel name, or SOURCE label.
- Written for a macro and markets reader.
- Keep the numbers, names and dates from the items when they are the point of the read.
- Never attach a year that does not appear in the items.

watch_ahead
- Dated events, deadlines, votes, data releases, political or military triggers that appear in the items.
- If there are none, return an empty list."""


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", (text or "").strip()) if p.strip()]


def _is_topic_heading(para: str, next_para: str | None) -> bool:
    p = (para or "").strip()
    if not p or _BOILERPLATE.match(p):
        return False
    if _BOLD_ONLY_LINE.match(p):
        return True
    m = _BOLD_LEADIN.match(p)
    if m:
        label = m.group(1).strip()
        rest = (m.group(2) or "").strip()
        if label and (not rest or len(label.split()) <= 28):
            return True
    words = [w for w in _WS.split(p) if w]
    if len(words) > 28:
        return False
    if not next_para:
        return False
    next_words = [w for w in _WS.split(next_para.strip()) if w]
    return len(next_words) >= max(40, len(words) * 2)


def deterministic_segment(raw_text: str) -> list[str]:
    """Split on title/lead-in lines and otherwise keep one item per paragraph."""
    paras = [
        p
        for p in _paragraphs(raw_text)
        if not _BOILERPLATE.match(p) and not is_metadata_line(p)
    ]
    if not paras:
        return []
    items: list[str] = []
    current: list[str] = []
    n_headings = 0
    for i, p in enumerate(paras):
        nxt = paras[i + 1] if i + 1 < len(paras) else None
        if _is_topic_heading(p, nxt):
            n_headings += 1
            if current:
                items.append("\n\n".join(current))
            current = [p]
        else:
            current.append(p)
    if current:
        items.append("\n\n".join(current))
    if n_headings >= 2:
        return items
    if len(paras) >= 2:
        return paras
    return items or paras


def none_sentinel(value: object) -> object:
    """Convert the grammar-friendly string 'none' to None after parse."""
    if isinstance(value, str) and value.strip().lower() == "none":
        return None
    return value


def source_matches_heading(source: str, known: set[str]) -> bool:
    s = (source or "").strip()
    if not s:
        return False
    if s in known:
        return True
    low = {k.lower() for k in known}
    return s.lower() in low


def _texts_from_segment_obj(obj: dict, *, known_headings: set[str] | None = None) -> list[str]:
    items = obj.get("items")
    if not isinstance(items, list):
        return []
    texts: list[str] = []
    known = known_headings or set()
    for it in items:
        if isinstance(it, str) and it.strip():
            texts.append(it.strip())
        elif isinstance(it, dict):
            src = str(it.get("source") or "").strip()
            if known and src and not source_matches_heading(src, known):
                log(f"Dropping segmented item with unknown source {src!r}")
                continue
            t = str(it.get("text") or it.get("item") or it.get("content") or "").strip()
            if t:
                texts.append(t)
    return texts


def segment_section(section: DigestSection, model: str) -> list[str]:
    raw_text = strip_metadata_from_text(section.raw_text)
    det = deterministic_segment(raw_text)
    n_paras = len(_paragraphs(raw_text))
    heading_items = sum(
        1
        for t in det
        if _is_topic_heading(_paragraphs(t)[0], _paragraphs(t)[1] if len(_paragraphs(t)) > 1 else None)
    )
    if len(det) >= 2 and heading_items >= 2:
        log(f"  deterministic split: {len(det)} item(s) from title/lead-in lines")
        return det

    user = (
        f"Source: {section.name}\n"
        f"Paragraphs in this section: {n_paras}. "
        "Do not merge distinct topics. Aim for about that many items "
        "(or one per **Lead-in:** / title line if those are present).\n\n"
        "Split the following section into discrete items. Copy each item's full text.\n\n"
        f"{raw_text}"
    )
    try:
        raw = openrouter_chat(
            SEGMENT_SYSTEM,
            user,
            model,
            max_tokens=400,
            temperature=0.0,
            format=SEGMENT_SCHEMA,
        )
        obj = parse_json_object(raw)
        texts = _texts_from_segment_obj(obj, known_headings={section.name})
    except (BriefError, ValueError, json.JSONDecodeError) as e:
        log(f"Segmentation JSON failed for {section.name}: {e}; using deterministic split")
        return det

    if not texts:
        log(f"Segmentation returned no items for {section.name}; using deterministic split")
        return det
    if len(det) >= 2 and len(texts) < max(2, (len(det) + 1) // 2):
        log(
            f"  LLM merged {len(det)} blocks into {len(texts)}; keeping deterministic split"
        )
        return det
    return texts


def fallback_item_from_text(source: str, text: str) -> dict | None:
    """Keep source claims when enrichment JSON is missing — do not invent."""
    raw = strip_metadata_from_text(text or "")
    if not raw:
        return None
    if is_metadata_line(raw) or is_source_explainer(raw, source):
        return None
    paras = _paragraphs(raw)
    first = paras[0]
    m = _BOLD_LEADIN.match(first) or _BOLD_ONLY_LINE.match(first)
    if m:
        headline = m.group(1).strip().rstrip(":").strip()
        rest_first = (m.group(2) if m.lastindex and m.lastindex >= 2 else "") or ""
        body_paras = ([rest_first.strip()] if rest_first.strip() else []) + paras[1:]
    else:
        headline = first.strip("*").strip()
        body_paras = paras[1:] if len(paras) > 1 and _is_topic_heading(first, paras[1] if len(paras) > 1 else None) else paras
    headline = clip_words(re.split(r"(?<=[.!?])\s+", headline)[0], HEADLINE_MAX_WORDS)
    body = " ".join(body_paras).strip() or first
    parts = [s.strip() for s in _SENTENCE_SPLIT.split(body) if s.strip()]
    bullets = [clip_words(s, BULLET_MAX_WORDS) for s in parts[:MAX_BULLETS]]
    if not bullets:
        bullets = [clip_words(body, BULLET_MAX_WORDS)]
    if not headline or not bullets:
        return None
    if is_metadata_line(headline) or is_source_explainer(headline, source):
        return None
    return normalize_item(
        {
            "headline": headline,
            "bullets": bullets,
            "implication": "",
            "region": "global",
            "asset_class": "none",
            "conviction": "med",
            "desk": "cross-cutting",
            "catalysts": [],
        },
        source=source,
        source_text=raw,
    )


def _parse_enrich_rows(raw: str) -> list[dict]:
    obj = parse_json_object(raw)
    if isinstance(obj.get("headline"), str):
        return [obj]
    rows = obj.get("items")
    if not isinstance(rows, list):
        raise ValueError("no enrich object")
    return [row for row in rows if isinstance(row, dict)]


def _enrich_one(source: str, src_text: str, model: str, *, known_headings: set[str] | None = None) -> list[dict]:
    src_text = strip_metadata_from_text(src_text)
    user = (
        f"Source name: {source}\n"
        "Enrich this one ITEM. Cover this item only. Headline and bullets must be content facts, "
        "not TITLE/URL/ID lines or a description of the channel.\n\n"
        f"ITEM:\n{src_text}"
    )
    raw = openrouter_chat(
        ENRICH_SYSTEM,
        user,
        model,
        max_tokens=400,
        temperature=0.0,
        format=ENRICH_SCHEMA,
    )
    rows = _parse_enrich_rows(raw)
    out: list[dict] = []
    known = known_headings or {source}
    for row in rows[:6]:
        src = str(row.get("source") or source).strip()
        if src and not source_matches_heading(src, known):
            log(f"Dropping enriched item with unknown source {src!r}")
            continue
        cleaned = normalize_item(row, source=source, source_text=src_text)
        if cleaned:
            out.append(cleaned)
    return out


def enrich_items(source: str, item_texts: list[str], model: str, *, known_headings: set[str] | None = None) -> list[dict]:
    out: list[dict] = []
    for i, src_text in enumerate(item_texts, 1):
        kept: list[dict] = []
        try:
            kept = _enrich_one(source, src_text, model, known_headings=known_headings)
        except (BriefError, ValueError, json.JSONDecodeError) as e:
            log(f"Enrichment JSON failed for {source} item {i}: {e}")
        if not kept:
            log(f"Using source-text fallback for {source} item {i}")
            fb = fallback_item_from_text(source, src_text)
            if fb:
                kept = [fb]
            else:
                log(f"Skipping empty/malformed item {i} from {source}")
                continue
        if len(kept) > 1:
            log(f"  item {i} yielded {len(kept)} distinct stories")
        out.extend(kept)
    return out


_PROPER_NAME = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")


def proper_name_spans(text: str) -> list[str]:
    """Multi-word capitalized spans (people and orgs), not sentence-initial singles."""
    return _PROPER_NAME.findall(text or "")


def names_grounded(claim: str, source: str) -> bool:
    """True when every proper-name span in `claim` appears in `source`.

    Spaces are ignored so ``Kobeissi Letter`` matches ``@KobeissiLetter``.
    A span missing from the source is an invented name (Jerome Powell on a
    video that never said it).
    """
    src = re.sub(r"\s+", "", (source or "").lower())
    for name in proper_name_spans(claim):
        if re.sub(r"\s+", "", name.lower()) not in src:
            return False
    return True


def drop_ungrounded_lines(lines: list[str], source: str) -> list[str]:
    kept: list[str] = []
    for line in lines:
        if names_grounded(line, source):
            kept.append(line)
            continue
        missing = [n for n in proper_name_spans(line) if re.sub(r"\s+", "", n.lower()) not in re.sub(r"\s+", "", (source or "").lower())]
        log(f"dropped ungrounded name(s) {missing}: {line[:160]}")
    return kept


def clip_words(text: str, n: int) -> str:
    words = _WS.split((text or "").strip())
    words = [w for w in words if w]
    if len(words) <= n:
        return " ".join(words)
    return " ".join(words[:n])


def sanitize_item(item: dict) -> dict | None:
    """Drop metadata headers and channel explainers; keep content-only fields."""
    if not item:
        return None
    source = str(item.get("source") or "").strip()
    headline = scrub_brief_line(str(item.get("headline") or ""), source)
    bullets: list[str] = []
    for b in item.get("bullets") or []:
        t = scrub_brief_line(str(b), source)
        if t:
            bullets.append(clip_words(t, BULLET_MAX_WORDS))
    if not headline:
        if not bullets:
            return None
        headline = clip_words(bullets[0], HEADLINE_MAX_WORDS)
    implication = scrub_brief_line(str(item.get("implication") or ""), source)
    if not bullets:
        bullets = [headline]
    out = dict(item)
    out["headline"] = clip_words(headline, HEADLINE_MAX_WORDS)
    out["bullets"] = bullets[:MAX_BULLETS]
    out["implication"] = clip_words(implication, IMPLICATION_MAX_WORDS) if implication else ""
    return out


def slugify(text: str, *, default: str = "none") -> str:
    s = (text or "").strip().lower().replace("&", " ")
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s or default


def slugify_source(name: str) -> str:
    return slugify(name, default="unknown")


def normalize_conviction(value: object) -> str:
    s = str(value or "").strip().lower()
    if s in {"h", "high"}:
        return "high"
    if s in {"m", "med", "medium", "mid"}:
        return "med"
    if s in {"l", "low"}:
        return "low"
    return "med"


def normalize_desk(value: object) -> str:
    s = slugify(str(value or ""), default="")
    aliases = {
        "geopolitics": "geo",
        "geopolitics-security": "geo",
        "security": "geo",
        "commodity": "commodities",
        "commodities-metals": "commodities",
        "metals": "commodities",
        "india-macro": "india",
        "india-macro-domestic": "india",
        "domestic": "india",
        "market": "markets",
        "other": "cross-cutting",
        "other-cross-cutting": "cross-cutting",
        "crosscutting": "cross-cutting",
        "overflow": "cross-cutting",
    }
    s = aliases.get(s, s)
    return s if s in DESK_IDS else "cross-cutting"


def normalize_asset(value: object) -> str:
    value = none_sentinel(value)
    if value is None:
        return "none"
    s = slugify(str(value or ""), default="none")
    aliases = {
        "rates": "rates-fi",
        "fi": "rates-fi",
        "fixed-income": "rates-fi",
        "bonds": "rates-fi",
        "credit": "rates-fi",
        "fx-currency": "fx",
        "currency": "fx",
        "equity": "equities",
        "stocks": "equities",
        "ag": "ag-commodities",
        "agriculture": "ag-commodities",
        "food": "ag-commodities",
        "commodities": "metals",
        "oil": "energy",
        "gas": "energy",
        "gold": "metals",
        "silver": "metals",
        "vol": "none",
        "n/a": "none",
        "na": "none",
        "null": "none",
    }
    s = aliases.get(s, s)
    return s if s in ASSET_CLASSES else "none"


def normalize_region(value: object) -> str:
    value = none_sentinel(value)
    if value is None:
        return "none"
    s = slugify(str(value or ""), default="global")
    aliases = {
        "usa": "us",
        "united-states": "us",
        "america": "us",
        "europe": "eu",
        "cn": "china",
        "in": "india",
        "jp": "japan",
        "ukraine": "russia-ukraine",
        "russia": "russia-ukraine",
        "uk": "eu",
        "middle-east": "mena",
        "gulf": "mena",
        "iran": "mena",
        "global-south": "global-em",
        "emerging": "em",
        "emerging-markets": "em",
        "worldwide": "global",
        "world": "global",
    }
    return aliases.get(s, s) or "global"


def derive_desk(*, asset_class: str, region: str, text: str) -> str:
    t = (text or "").lower()
    if region == "india" or "india" in t or "rbi" in t or "rupee" in t:
        return "india"
    if any(k in t for k in ("war", "ukraine", "iran", "nato", "sanction", "military", "hamas", "israel")):
        return "geo"
    if asset_class in {"metals", "energy", "ag-commodities", "commodities"}:
        return "commodities"
    if asset_class in {"rates-fi", "fx", "equities", "crypto", "rates", "equity", "credit"}:
        return "markets"
    return "cross-cutting"


def derive_conviction(text: str, asset_class: str) -> str:
    t = (text or "").lower()
    if any(k in t for k in ("invasion", "default", "breakout", "emergency", "halt", "encircle")):
        return "high"
    if any(k in t for k in ("local", "civic", "brand", "celebrity")):
        return "low"
    return "med"


def normalize_item(row: dict, *, source: str, source_text: str) -> dict | None:
    headline = clip_words(str(row.get("headline") or "").strip(), HEADLINE_MAX_WORDS)
    if not headline:
        return None
    if not names_grounded(headline, source_text):
        log(f"dropped ungrounded headline for {source}: {headline[:160]}")
        return None
    bullets_raw = row.get("bullets") or []
    if isinstance(bullets_raw, str):
        bullets_raw = [bullets_raw]
    bullets: list[str] = []
    for b in bullets_raw:
        t = clip_words(str(b).strip(), BULLET_MAX_WORDS)
        if t and names_grounded(t, source_text):
            bullets.append(t)
        elif t:
            log(f"dropped ungrounded bullet for {source}: {t[:160]}")
    if not bullets:
        fallback = clip_words(source_text, BULLET_MAX_WORDS)
        if fallback:
            bullets = [fallback]
        else:
            return None
    bullets = bullets[:MAX_BULLETS]
    impl_raw = none_sentinel(row.get("implication"))
    implication = clip_words(str(impl_raw or "").strip(), IMPLICATION_MAX_WORDS)
    if implication and not names_grounded(implication, source_text):
        log(f"dropped ungrounded implication for {source}: {implication[:160]}")
        implication = ""
    region = normalize_region(row.get("region"))
    asset_class = normalize_asset(row.get("asset_class"))
    desk = derive_desk(asset_class=asset_class, region=region, text=source_text)
    conviction = derive_conviction(source_text, asset_class)
    catalysts = []
    raw_c = row.get("catalysts") or []
    if isinstance(raw_c, dict):
        raw_c = [raw_c]
    if isinstance(raw_c, list):
        for c in raw_c:
            if isinstance(c, str) and c.strip() and names_grounded(c, source_text):
                catalysts.append({"text": c.strip(), "date": ""})
            elif isinstance(c, dict):
                t = str(c.get("text") or c.get("event") or c.get("catalyst") or "").strip()
                d = str(c.get("date") or "").strip()
                if t and names_grounded(t, source_text):
                    catalysts.append({"text": t, "date": d})
    return sanitize_item(
        {
            "headline": headline,
            "bullets": bullets,
            "implication": implication,
            "region": region,
            "asset_class": asset_class,
            "conviction": conviction,
            "desk": desk,
            "source": source,
            "src_slug": slugify_source(source),
            "catalysts": catalysts,
            "source_text": source_text,
        }
    )


def synthesize_bluf_watch(items: list[dict], tldr: str, model: str) -> tuple[list[str], list[str]]:
    compact = []
    for it in items:
        compact.append(
            {
                "headline": it["headline"],
                "implication": it.get("implication") or "",
                "conviction": it["conviction"],
                "desk": it["desk"],
                "region": it["region"],
                "asset_class": it["asset_class"],
                "source": it["source"],
                "catalysts": it.get("catalysts") or [],
                "bullets": it["bullets"],
            }
        )
    user = (
        "Digest TL;DR (context only; do not add facts that are not in items):\n"
        f"{tldr or '(none)'}\n\n"
        "Enriched items:\n"
        f"{json.dumps(compact, ensure_ascii=False)}"
    )
    try:
        raw = openrouter_chat(
            SYNTH_SYSTEM,
            user,
            model,
            max_tokens=400,
            temperature=0.0,
            format=SYNTH_SCHEMA,
        )
        obj = parse_json_object(raw)
    except (BriefError, ValueError, json.JSONDecodeError) as e:
        log(f"BLUF synthesis failed ({e}); ranking from high-conviction items")
        return fallback_bluf_watch(items)

    bluf = obj.get("bluf") or obj.get("bottom_line") or []
    watch = obj.get("watch_ahead") or obj.get("watch") or []
    if isinstance(bluf, str):
        bluf = [bluf]
    if isinstance(watch, str):
        watch = [watch]
    sources = [str(it.get("source") or "") for it in items]
    corpus = "\n".join(
        [tldr or ""] + [str(it.get("source_text") or "") for it in items]
    )
    bluf_out = drop_ungrounded_lines(
        scrub_brief_lines(
            [clip_words(str(x).strip(), BLUF_MAX_WORDS) for x in bluf if str(x).strip()],
            sources,
        ),
        corpus,
    )
    watch_out = drop_ungrounded_lines(
        scrub_brief_lines([str(x).strip() for x in watch if str(x).strip()], sources),
        corpus,
    )
    if len(bluf_out) < 3:
        fb, _ = fallback_bluf_watch(items)
        for line in fb:
            if line not in bluf_out:
                bluf_out.append(line)
            if len(bluf_out) >= 3:
                break
    bluf_out = bluf_out[:5]
    if not bluf_out:
        bluf_out, watch_fb = fallback_bluf_watch(items)
        if not watch_out:
            watch_out = watch_fb
    if not watch_out:
        watch_out = catalysts_from_items(items)
    return bluf_out, watch_out


def fallback_bluf_watch(items: list[dict]) -> tuple[list[str], list[str]]:
    ranked = sorted(items, key=lambda it: CONVICTION_RANK.get(it["conviction"], 9))
    bluf: list[str] = []
    for it in ranked:
        if it["conviction"] == "low" and len(bluf) >= 3:
            continue
        line = it["headline"]
        extra = it.get("implication") or (it["bullets"][0] if it["bullets"] else "")
        if extra and extra.lower() not in line.lower():
            line = clip_words(f"{line} — {extra}", BLUF_MAX_WORDS)
        line = scrub_brief_line(line, str(it.get("source") or ""))
        if line and line not in bluf:
            bluf.append(line)
        if len(bluf) >= 5:
            break
    sources = [str(it.get("source") or "") for it in items]
    return scrub_brief_lines(bluf[:5], sources), catalysts_from_items(items)


def catalysts_from_items(items: list[dict]) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()
    for it in items:
        for c in it.get("catalysts") or []:
            text = str(c.get("text") or "").strip()
            date = str(c.get("date") or "").strip()
            if not text:
                continue
            line = f"{text} ({date})" if date else text
            key = line.lower()
            if key in seen:
                continue
            seen.add(key)
            lines.append(line)
    return lines


# --------------------------------- render ----------------------------------- #


def yaml_quote(value: str, *, always: bool = False) -> str:
    if value == "":
        return '""'
    if always or re.search(r'[:#\[\]{},&*?|!>%@`"\']', value) or value != value.strip() or " " in value:
        return json.dumps(value, ensure_ascii=False)
    return value


def yaml_list(values: list[str], *, quote_all: bool = False) -> str:
    inner = ", ".join(yaml_quote(v, always=quote_all) for v in values)
    return f"[{inner}]"


def item_tag_line(item: dict) -> str:
    desk = DESK_TAG.get(item["desk"], "cross-cutting")
    return (
        f"#{desk} #region/{item['region']} #asset/{item['asset_class']} "
        f"#conviction/{item['conviction']} #src/{item['src_slug']}"
    )


def render_item(item: dict) -> str:
    lines = [f"### {item['headline']}"]
    for b in item["bullets"]:
        lines.append(f"- {b}")
    if item.get("implication"):
        lines.append(f"**So what:** {item['implication']}")
    lines.append(item_tag_line(item))
    return "\n".join(lines)


def render_brief(
    *,
    date_iso: str,
    items: list[dict],
    bluf: list[str],
    watch: list[str],
) -> str:
    cleaned_items: list[dict] = []
    for it in items:
        got = sanitize_item(it)
        if got:
            cleaned_items.append(got)
    items = cleaned_items

    desks_present: list[str] = []
    by_desk: dict[str, list[dict]] = {d: [] for d, _, _ in DESKS}
    for it in items:
        desk = it["desk"] if it["desk"] in by_desk else "cross-cutting"
        by_desk[desk].append(it)
    for desk_id, _, slug in DESKS:
        if by_desk[desk_id]:
            desks_present.append(slug)

    sources: list[str] = []
    seen_src: set[str] = set()
    for it in items:
        if it["source"] not in seen_src:
            seen_src.add(it["source"])
            sources.append(it["source"])

    bluf = scrub_brief_lines(bluf, sources)
    watch = scrub_brief_lines(watch, sources)

    tags = ["daily-brief", *desks_present]
    parts = [
        "---",
        f'title: "Analyst Brief — {date_iso}"',
        f"date: {date_iso}",
        "type: daily-brief",
        f"tags: {yaml_list(tags)}",
        f"sources: {yaml_list(sources, quote_all=True)}",
        "---",
        "",
        f"# Analyst Brief — {date_iso}",
        "",
        "## Bottom line up front",
    ]
    for line in bluf:
        parts.append(f"- {line}")
    if not bluf:
        parts.append("- No high-signal items parsed from today's digest.")

    for desk_id, heading, _slug in DESKS:
        group = by_desk[desk_id]
        if not group:
            continue
        parts.append("")
        parts.append(f"## {heading}")
        group = sorted(group, key=lambda it: CONVICTION_RANK.get(it["conviction"], 9))
        for it in group:
            parts.append(render_item(it))
            parts.append("")

    parts.append("## Watch ahead / catalysts")
    if watch:
        for line in watch:
            parts.append(f"- {line}")
    else:
        parts.append("- No dated catalysts cited in today's source notes.")
    parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def default_output_path(digest_path: Path, date_iso: str) -> Path:
    return digest_path.parent / f"analyst-brief-{date_iso}.docx"


def write_brief_artifacts(markdown: str, path: Path) -> Path:
    """Write debug .md plus the Word file Telegram sends.

    Returns the .docx path even when ``path`` was given as ``.md``.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    md_path = path.with_suffix(".md")
    md_path.write_text(markdown, encoding="utf-8")
    docx_path = path.with_suffix(".docx")
    from yt_summarize import write_brief_docx

    write_brief_docx(markdown, docx_path)
    return docx_path


def desk_counts(items: list[dict]) -> dict[str, int]:
    counts = {d: 0 for d, _, _ in DESKS}
    for it in items:
        desk = it["desk"] if it["desk"] in counts else "cross-cutting"
        counts[desk] += 1
    return counts


def run_pipeline(digest_path: Path, *, model: str, date_override: str | None = None) -> tuple[str, dict]:
    parsed = parse_digest_docx(digest_path)
    date_iso = date_override or parsed.date_iso
    log(f"Parsed {digest_path.name}: date={date_iso}, sections={len(parsed.sections)}")
    if parsed.tldr:
        log(f"TL;DR length: {len(parsed.tldr.split())} words")
    all_items: list[dict] = []
    for section in parsed.sections:
        log(f"Segmenting section: {section.name}")
        texts = segment_section(section, model)
        log(f"  {len(texts)} item(s)")
        if not texts:
            continue
        log(f"Enriching section: {section.name}")
        enriched = enrich_items(
            section.name,
            texts,
            model,
            known_headings={s.name for s in parsed.sections},
        )
        kept = [it for it in (sanitize_item(row) for row in enriched) if it]
        log(f"  kept {len(kept)} item(s)")
        all_items.extend(kept)

    if not all_items:
        raise BriefError("No items survived segmentation/enrichment.")

    bluf, watch = synthesize_bluf_watch(all_items, parsed.tldr, model)
    markdown = render_brief(date_iso=date_iso, items=all_items, bluf=bluf, watch=watch)
    meta = {
        "date_iso": date_iso,
        "sections": [s.name for s in parsed.sections],
        "item_count": len(all_items),
        "desk_counts": desk_counts(all_items),
        "sources": list(dict.fromkeys(it["source"] for it in all_items)),
        "bluf": bluf,
        "watch": watch,
    }
    return markdown, meta
