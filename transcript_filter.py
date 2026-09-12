"""Deterministic ad / sponsor removal before the model sees the transcript.

SponsorBlock is primary when cues have start/duration. A conservative regex
window is the fallback when the API has no segments or the transcript is
plain text (Whisper / flattened VTT). Never blocks the pipeline.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

import requests

SPONSORBLOCK_URL = "https://sponsor.ajay.app/api/skipSegments"
SPONSORBLOCK_TIMEOUT = 3.0
SPONSORBLOCK_CATEGORIES = [
    "sponsor",
    "selfpromo",
    "interaction",
    "intro",
    "outro",
    "preview",
    "music_offtopic",
]

_PROMO_PHRASE = re.compile(
    r"(?i)\b("
    r"brought to you by|use code|link in the description|link in description|"
    r"smash that|patreon\.com|sponsor of today'?s|before we get started"
    r")\b"
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")

_segment_cache: dict[str, list[tuple[float, float]]] = {}


def _log(msg: str) -> None:
    try:
        print(f"[ads] {msg}", flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        fallback = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(f"[ads] {fallback}", flush=True)


def fetch_sponsor_segments(video_id: str) -> list[tuple[float, float]]:
    """Return (start, end) seconds. 404 = no segments. Timeouts never raise."""
    vid = (video_id or "").strip()
    if not vid:
        return []
    if vid in _segment_cache:
        return list(_segment_cache[vid])
    params = {
        "videoID": vid,
        "categories": json.dumps(SPONSORBLOCK_CATEGORIES),
    }
    try:
        r = requests.get(SPONSORBLOCK_URL, params=params, timeout=SPONSORBLOCK_TIMEOUT)
    except requests.RequestException as e:
        _log(f"SponsorBlock skip for {vid}: {type(e).__name__}")
        _segment_cache[vid] = []
        return []
    if r.status_code == 404:
        _segment_cache[vid] = []
        return []
    if not r.ok:
        _log(f"SponsorBlock HTTP {r.status_code} for {vid}; treating as no segments")
        _segment_cache[vid] = []
        return []
    try:
        data = r.json()
    except ValueError:
        _segment_cache[vid] = []
        return []
    segs: list[tuple[float, float]] = []
    if isinstance(data, list):
        for row in data:
            if not isinstance(row, dict):
                continue
            pair = row.get("segment")
            if not isinstance(pair, list) or len(pair) < 2:
                continue
            try:
                start, end = float(pair[0]), float(pair[1])
            except (TypeError, ValueError):
                continue
            if end > start:
                segs.append((start, end))
    _segment_cache[vid] = segs
    return list(segs)


def _cue_midpoint(cue: dict[str, Any]) -> float | None:
    try:
        start = float(cue.get("start"))
        duration = float(cue.get("duration") or 0.0)
    except (TypeError, ValueError):
        return None
    return start + duration / 2.0


def _cues_timestamped(cues: list[dict[str, Any]] | None) -> bool:
    if not cues:
        return False
    return any(_cue_midpoint(c) is not None for c in cues)


def strip_segments(
    timestamped_transcript: list[dict[str, Any]],
    segments: list[tuple[float, float]],
) -> list[dict[str, Any]]:
    """Drop every cue whose midpoint falls inside a SponsorBlock segment."""
    if not segments:
        return list(timestamped_transcript)
    kept: list[dict[str, Any]] = []
    for cue in timestamped_transcript:
        mid = _cue_midpoint(cue)
        if mid is None:
            kept.append(cue)
            continue
        if any(start <= mid <= end for start, end in segments):
            continue
        kept.append(cue)
    return kept


def join_cues(cues: list[dict[str, Any]]) -> str:
    parts = []
    for cue in cues:
        piece = str(cue.get("text") or "").strip()
        if piece:
            parts.append(piece)
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def cue_span_seconds(cues: list[dict[str, Any]]) -> float:
    total = 0.0
    for cue in cues:
        try:
            total += float(cue.get("duration") or 0.0)
        except (TypeError, ValueError):
            continue
    return total


def strip_promo_regex(text: str) -> str:
    """Delete one sentence before and three after each promo-phrase hit."""
    raw = (text or "").strip()
    if not raw:
        return raw
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(raw) if s.strip()]
    if not sentences:
        return raw
    hits = [i for i, sent in enumerate(sentences) if _PROMO_PHRASE.search(sent)]
    if not hits:
        return raw
    drop: set[int] = set()
    for i in hits:
        for j in range(max(0, i - 1), min(len(sentences), i + 4)):
            drop.add(j)
    kept = [s for i, s in enumerate(sentences) if i not in drop]
    if not kept:
        kept = [s for i, s in enumerate(sentences) if i not in set(hits)]
    return " ".join(kept).strip() or raw


def filter_transcript(
    text: str,
    *,
    video_id: str = "",
    cues: list[dict[str, Any]] | None = None,
) -> str:
    """Strip ads. Timestamped cues + SponsorBlock when possible; else regex.

    Logs removed seconds. Never raises.
    """
    original = text or ""
    removed_s = 0.0
    try:
        segs = fetch_sponsor_segments(video_id) if video_id else []
        if _cues_timestamped(cues) and segs:
            before = cue_span_seconds(cues)
            kept = strip_segments(cues, segs)
            after = cue_span_seconds(kept)
            removed_s = max(0.0, before - after)
            text = join_cues(kept) or original
        elif _cues_timestamped(cues) and not segs:
            text = join_cues(cues) or original
            text = strip_promo_regex(text)
        else:
            text = strip_promo_regex(original)
        if segs and not _cues_timestamped(cues):
            _log(
                f"{video_id or '?'}: SponsorBlock has {len(segs)} segment(s) but "
                "transcript has no timestamps; regex-only fallback"
            )
    except Exception as e:
        _log(f"filter failed for {video_id or '?'}: {type(e).__name__}; using original text")
        text = original
        removed_s = 0.0
    _log(f"{video_id or '?'}: removed {removed_s:.1f}s of sponsor/self-promo spans")
    return (text or "").strip() or original
