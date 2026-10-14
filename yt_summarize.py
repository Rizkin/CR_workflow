#!/usr/bin/env python3
"""
yt_summarize.py - YouTube video summarizer.

Pipeline:
  1. Fetch captions via youtube-transcript-api (fast, free). HTTP 429 / IpBlocked is
     retried with backoff (not treated as "no captions"), then yt-dlp .vtt subtitles.
  2. If captions are still rate-limited or missing, Whisper: local faster-whisper first,
     then Groq if GROQ_API_KEY is set, then OpenRouter STT if a key exists. A 429 with
     no STT provider fails that video as rate-limited (not "no captions").
  3. Summarize the transcript with Ollama (qwen3.5:2b by default; OpenRouter optional
     fallback) — concise TL;DR + key points.
  4. Deliver to Telegram (auto-split for the 4096-char limit) and save a local .md copy.
  5. After `--channels FILE`, if at least one video was newly summarized, also build a
     combined daily digest (markdown + Word). Channel runs serialize GPU: all captions,
     then all Whisper, then unload Whisper, then all Ollama. The daily job sends only
     the analyst brief via Telegram sendDocument — not the digest .docx/.md.

A channel URL (@handle, /channel/, /c/, /user/) lists recent uploads and summarizes
each video from the last N days (default 1, UTC rolling). A playlist URL
(`/playlist?list=ID`) is listed the same way and filtered on the same upload-date
window, so a playlist contributes nothing on days its videos were not published;
its summaries go to `summaries/<Playlist Title>/`. A watch URL that carries `&list=`
is still a single video. `--ist-yesterday` / `--date` use IST calendar days instead
(the daily 7:00 a.m. job): `--days` calendar days ending with the content day.
`--channels FILE` runs that for many sources, one folder per source, skipping videos
already saved (including ones already summarized under another source's folder).
Videos longer than 90 minutes (configurable) are skipped before captions/Whisper/LLM.
`--digest` rebuilds the combined digest from on-disk summaries in that same day window.
`--digest-docx` rebuilds only the Word file from an existing `digest_YYYYMMDD.md`
(no LLM / no re-summarization).

Usage:
    python yt_summarize.py "https://www.youtube.com/watch?v=VIDEO_ID"
    python yt_summarize.py VIDEO_ID --no-telegram
    python yt_summarize.py VIDEO_ID --model google/gemini-2.5-flash
    python yt_summarize.py "https://www.youtube.com/@TheDuran" --days 1 --no-telegram
    python yt_summarize.py "https://www.youtube.com/playlist?list=PLxxxx" --days 1
    python yt_summarize.py --channels channels.txt --days 1 --no-telegram
    python yt_summarize.py --digest --days 1
    python yt_summarize.py --digest --channels channels.txt --ist-yesterday
    python yt_summarize.py --digest --date 2026-08-25
    python yt_summarize.py --digest-docx
    python yt_summarize.py --digest-docx summaries/digest_20260825.md --no-telegram

Configuration lives in a .env file next to this script (see env.example).
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from token_usage import (
    DEFAULT_LOOKBACK_DAYS,
    IST,
    as_ist,
    in_ist_window,
    ist_content_days,
    ist_content_window,
    ist_yesterday_window,
    parse_iso_date,
)
from error_log import append_runtime_error, record_job_failure
from llm_client import (
    LlmError,
    LlmRateLimitError,
    chat as llm_chat,
    default_model as llm_default_model,
)
from postprocess import MAX_TAGS as POST_MAX_TAGS
from postprocess import apply_summary_guard
from transcript_filter import filter_transcript
import whisper_local
from tweet_pull import X_DESK_NAME, is_tweets_summary_file

load_dotenv()

# ------------------------------- configuration ------------------------------ #

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-5.5").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = llm_default_model()

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_WHISPER_MODEL = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo").strip()
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
OPENROUTER_TRANSCRIBE_URL = "https://openrouter.ai/api/v1/audio/transcriptions"
OPENROUTER_TRANSCRIBE_MODEL = os.getenv(
    "OPENROUTER_TRANSCRIBE_MODEL", "openai/whisper-large-v3"
).strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
# Intended human recipient (docs + resolve helper). Bot API cannot
# address by phone — TELEGRAM_CHAT_ID is what sendMessage/sendDocument use.
TELEGRAM_RECIPIENT_PHONE = os.getenv("TELEGRAM_RECIPIENT_PHONE", "+61452402793").strip()

# Words per chunk before switching from single-pass to map-reduce summarization.
# Cloud models keep the older 14k-word cutoff. Local qwen3.5:2b chunks earlier
# (3500) because long-span reasoning quality on a 2B is the constraint, not KV.
MAX_WORDS_SINGLE_PASS = int(os.getenv("MAX_WORDS_SINGLE_PASS", "14000"))
OLLAMA_MAX_WORDS_SINGLE_PASS = int(os.getenv("OLLAMA_MAX_WORDS_SINGLE_PASS", "3500"))
CHUNK_TARGET_WORDS = int(os.getenv("CHUNK_TARGET_WORDS", "1800"))
CHUNK_OVERLAP_WORDS = int(os.getenv("CHUNK_OVERLAP_WORDS", "150"))
CHUNK_MIN_TAIL_RATIO = float(os.getenv("CHUNK_MIN_TAIL_RATIO", "0.40"))
DIGEST_MAX_WORDS_SINGLE_PASS = int(os.getenv("DIGEST_MAX_WORDS_SINGLE_PASS", "3500"))
MAX_KEY_POINTS_SINGLE = int(os.getenv("MAX_KEY_POINTS_SINGLE", "20"))
MAX_KEY_POINTS_LONG = int(os.getenv("MAX_KEY_POINTS_LONG", "24"))
CHUNK_BULLETS_MIN = 3
CHUNK_BULLETS_MAX = 8
# When a hard word cut would land mid-sentence, snap to the nearest . ? ! inside
# this many words of the target.
CHUNK_SENTENCE_SNAP_WORDS = 80
TIMESTAMP_GAP_SECONDS = 2.0

# Cap for the FINAL_SYSTEM summary. Tags/Entities are the last lines emitted, so a
# truncated long-interview summary loses exactly those fields. A 12k-word
# transcript needs ~600 body words (~800+ tokens) plus TL;DR/Tags/Entities; the
# old 900-token default cut those mid-sentence. Ceiling, not a target.
SUMMARY_MAX_TOKENS = int(os.getenv("SUMMARY_MAX_TOKENS", "2800"))
# Digest body is stitched from on-disk extracts. This cap is only for the short
# daily TL;DR (3–5 sentences). The old 900-token full-rewrite hit num_predict
# mid-bullet on a 5-source day and still wrote the file.
DIGEST_MAX_TOKENS = int(os.getenv("DIGEST_MAX_TOKENS", "800"))

# Audio is split into segments this long (seconds) before Whisper, so each file
# stays far under Groq's upload limit even for a multi-hour video.
AUDIO_SEGMENT_SECONDS = int(os.getenv("AUDIO_SEGMENT_SECONDS", "600"))

TELEGRAM_LIMIT = 4000  # true cap is 4096; leave headroom.
TELEGRAM_CAPTION_LIMIT = 1024  # sendDocument caption cap.

# Fetch upload dates in this many videos per yt-dlp call.
CHANNEL_DATE_BATCH = 10

# Compact template-first prompt for qwen3.5:2b. Validator/repair/provenance
# in postprocess.py own format, promo drops, and number copying.
FINAL_SYSTEM = (
    "You write a summary of a video from a messy auto-transcript. English only. Use only this transcript.\n"
    "\n"
    "OUTPUT EXACTLY THIS SHAPE. No title, no preamble, no extra sections.\n"
    "\n"
    "TL;DR: <2-3 sentences: what the talk is about and the speaker's conclusion.>\n"
    "Key points:\n"
    "- <one idea>\n"
    "- <one idea>\n"
    "Tags: <lowercase hyphenated topics, comma-separated>\n"
    "Entities: <names of people, companies, tickers, products, places, comma-separated>\n"
    "\n"
    "EXAMPLE OF A CORRECT OUTPUT (format only — never copy its names, numbers, dates, or claims)\n"
    "\n"
    "TL;DR: A shipping analyst walks through congestion at a Red Sea chokepoint and argues insurers will keep war-risk premiums elevated. He expects more cargo to reroute around Africa until escorts resume.\n"
    "Key points:\n"
    "- He says average transit delays hit 12 days at Bab el-Mandeb and calls the backlog sticky.\n"
    "- She cites Tanker Trackers figures showing 18 laden VLCCs waiting, and argues premiums will not ease before escorts resume.\n"
    "- He expects Cape of Good Hope routings to stay common through the next quarter if attacks continue.\n"
    "Tags: shipping, red-sea, insurance, tanker-routes, interview\n"
    "Entities: Bab el-Mandeb, Tanker Trackers, Cape of Good Hope\n"
    "\n"
    "BULLETS\n"
    "- One idea per bullet, 2-4 sentences. Include the figures and the argument, not a one-line gloss.\n"
    "- Order by the video's sequence, not by importance.\n"
    "- Never describe the channel or show. No 'X provides an overview of its strategy'. Only claims from the talk.\n"
    "- Attribute, never assert: \"He argues...\", \"She cites...\". Keep hedges: might, expects, roughly.\n"
    "- Copy numbers, dates, tickers and names exactly as spoken. Do not round, convert or correct.\n"
    "- If two speakers disagree, say who holds which view.\n"
    "- If a word or number is garbled, write [unclear] or leave it out. Never guess a name or a number.\n"
    "- Keep any disclosure of a position, holding or payment. One bullet.\n"
    "\n"
    "DELETE. Never a bullet, tag or entity:\n"
    "ads, sponsors, \"brought to you by\", product pitches, subscribe, like, bell, Patreon, Discord, merch, newsletter, course sales, discount codes, giveaways, \"link in description\", welcome-backs, outros, episode numbers, recaps of last time, \"watch my other videos\".\n"
    "\n"
    "TAGS\n"
    "Subject matter discussed at length. Lowercase, hyphens for multi-word, singular. No sentiment. No meta words: video, summary, news, technology, business. Optional last tag if the format is obvious: interview, lecture, tutorial, panel, earnings-call, product-demo.\n"
    "\n"
    "ENTITIES\n"
    "Copy names exactly as they appear. Do not expand tickers or abbreviations. Skip names that appear only in ads. A topic like \"gold\" or \"inflation\" is a tag, not an entity. If there are no named entities, write the single word: none\n"
    "\n"
    "If the transcript is empty or cut off, still use the template, then add one final line:\n"
    "NOTE: partial transcript\n"
    "\n"
    "Stop after Entities."
)

# Map step. Bullets only — reduce owns the template. Avoid the output labels
# TL;DR / Tags / Entities so a 2B does not emit them here.
CHUNK_SYSTEM = (
    "Extract bullets from THIS PART ONLY of a video transcript. English. The transcript is auto-generated and contains ASR errors.\n"
    "\n"
    "Output bullets only. No title line, no tags line, no entities line, no preamble, no closing.\n"
    "\n"
    "- One idea per bullet, 1-2 sentences.\n"
    "- Order by this part's sequence.\n"
    "- Attribute, never assert. Keep hedges.\n"
    "- Copy numbers, dates, names and tickers exactly. Do not round or correct.\n"
    "- Garbled words: write [unclear] or leave out. Never guess.\n"
    "- Add nothing that is not in this part.\n"
    "- Keep any disclosure of a position, holding or payment.\n"
    "\n"
    "DELETE: ads, sponsors, subscribe, like, Patreon, merch, newsletter, course pitches, discount codes, intros, outros, episode recaps."
)

# Reduce-step user prefix. System prompt stays FINAL_SYSTEM.
# Blocks labelled exactly --- Chunk {i} of {n} ---.
REDUCE_USER_PREFIX = (
    "The blocks below are notes already extracted from consecutive parts of ONE video. "
    "They are notes, not the answer, and not a transcript.\n"
    "\n"
    "Merge them into ONE summary in the required template: one TL;DR, one Key points list "
    "in video order, one Tags line, one Entities line. Merge duplicates. Drop any leftover "
    "ads or self-promotion. Add no fact that is not in the notes.\n\n"
)

DIGEST_SYSTEM = (
    "Write a 3-5 sentence daily TL;DR from already-written notes. Use only these notes. "
    "Invent nothing: no claims, numbers, names, dates, videos or sources.\n"
    "\n"
    "OUTPUT EXACTLY one block:\n"
    "TL;DR: <3-5 sentences. Themes and concrete claims that appear in more than one source, "
    "plus any single-source claim that carries a number, a date or a named actor.>\n"
    "\n"
    "RULES\n"
    "- First line is TL;DR:\n"
    "- Cover every SOURCE that carries a number, a date or a named actor.\n"
    "- Keep numbers, names, tickers and dates as written.\n"
    "- English. No headings, no bullets, no document title, no date, no closing.\n"
    "- Stop after the TL;DR."
)

DIGEST_MAP_USER_PREFIX = (
    "Below are partial digests from consecutive subsets. Merge into ONE digest: "
    "one TL;DR and one section per source. Merge duplicate sources. Add no videos and no claims.\n\n"
)

_DIGEST_FILE = re.compile(r"^digest_\d{8}\.(md|docx)$", re.I)

_WIN_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_YT_ID_IN_NAME = re.compile(r"_([A-Za-z0-9_-]{11})\.md$")
_YT_URL_ID = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|v/|embed/|shorts/|live/)|v=)([A-Za-z0-9_-]{11})"
)

# The header `save_summary_from_transcript` prepends to every saved summary: the
# 🎬 title/byline line, the watch URL, and `(summary via {source})`.
SUMMARY_HEADER_LINES = 3
_HEADER_TITLE_LINE = re.compile("^\U0001f3ac")
_HEADER_URL_LINE = re.compile(r"^(?:https?://)?(?:www\.|m\.)?(?:youtu\.be/|youtube\.com/)", re.I)
_HEADER_SOURCE_LINE = re.compile(r"^\(summary via\b[^)]*\)$", re.I)

# Section labels of the FINAL_SYSTEM contract, tolerant of bold markers.
_TLDR_LINE = re.compile(r"^\**\s*TL;DR\s*\**\s*:", re.I)
_KEY_POINTS_LINE = re.compile(r"^\**\s*Key\s+points\b", re.I)
_TAGS_LINE = re.compile(r"^\**\s*Tags\s*\**\s*:\s*(.*)$", re.I)
_ENTITIES_LINE = re.compile(r"^\**\s*Entities\s*\**\s*:\s*(.*)$", re.I)
_NOTE_LINE = re.compile(r"^\**\s*NOTE\s*\**\s*:", re.I)
_BULLET_LINE = re.compile(r"^\s*[-*\u2022]\s+")

MAX_TAGS = POST_MAX_TAGS

# Self-promo bullets the local model keeps emitting despite the prompt. Each pattern
# has to be unambiguous on its own: a false positive silently deletes real content,
# which is far worse than leaving one outro bullet in.
_SELF_PROMO_BULLET = tuple(
    re.compile(p, re.I)
    for p in (
        r"\blike,?\s+(and\s+)?subscribe\b",
        r"\bsubscrib\w*\s+to\s+(the|our|my|this|his|her|their)\s+\w*\s*channel\b",
        r"\bhit\s+(the\s+)?(like|bell|subscribe)\b",
        r"\b(ring|smash|click)\s+(the\s+)?(bell|like)\b",
        r"\bnotification\s+bell\b",
        r"\bpatreon\b",
        r"\bbuy\s*me\s*a\s*coffee\b",
        r"\bjoin\s+(the|our|my|his|her|their)\s+(discord|telegram|community|patreon)\b",
        r"\bmerch(andise)?\b",
        r"\blinks?\s+(are\s+)?in\s+the\s+(description|bio|comments)\b",
        r"\b(my|our|his|her|their)\s+other\s+videos?\b",
        r"\bstart(ed|ing)\s+(this|their|his|her|my|the)\s+(own\s+)?(youtube\s+)?channel\b",
        r"\b(talk|talking|speak|speaking)\s+about\s+(this|that|it)\s+again\b",
        r"\bsee\s+you\s+(next\s+time|again|in\s+the\s+next)\b",
        r"\bthanks?\s+(you\s+)?for\s+watching\b",
        r"\b(discount|promo|coupon)\s+code\b",
    )
)

# Never let the self-promo filter gut a summary: if it wants this much of the
# bullet list, the patterns are matching content, so keep everything and say so.
_SELF_PROMO_MAX_SHARE = 0.30


class SummarizerError(Exception):
    """Any expected, user-facing failure."""


class RateLimitError(SummarizerError):
    """HTTP 429 / rate-limit still failing after retries — skip this video."""


class CaptionRateLimitError(RateLimitError):
    """YouTube timedtext 429 / IpBlocked after retries and yt-dlp subtitle fetch."""


@dataclass
class VideoJob:
    """One video in a phased channel/daily run (captions → Whisper → summarize)."""

    video_id: str
    channel_url: str
    channel_dir: Path
    title_hint: str = ""
    upload_dt: datetime | None = None
    duration_s: int | None = None
    notify_telegram: bool = True
    transcript: str = ""
    source: str = ""
    needs_whisper: bool = False
    failed: str = ""
    saved_path: Path | None = None
    meta: dict = field(default_factory=dict)


def _configure_stdio() -> None:
    """Avoid UnicodeEncodeError on Windows consoles (cp1252 can't print 🎬 etc.)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def safe_print(msg: str = "", *, file=None) -> None:
    """Print without crashing if the console encoding can't represent a character."""
    stream = sys.stderr if file is sys.stderr else (file or sys.stdout)
    try:
        print(msg, file=stream, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        fallback = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(fallback, file=stream, flush=True)


def log(msg: str) -> None:
    safe_print(f"[yt-summarize] {msg}")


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


# Cap how many /videos-tab entries we inspect (avoids hammering YouTube).
CHANNEL_INSPECT_LIMIT = max(1, _env_int("CHANNEL_INSPECT_LIMIT", 40))
# Sequential pacing — never parallelize OpenRouter / Groq / YouTube calls.
# 15s default: a 14-video morning batch at 4s was enough to trip timedtext 429 / IpBlocked.
REQUEST_DELAY_SECONDS = max(0.0, _env_float("REQUEST_DELAY_SECONDS", 15.0))
CHANNEL_DELAY_SECONDS = max(0.0, _env_float("CHANNEL_DELAY_SECONDS", 10.0))
# Pause before each upload-date batch so a longer channels.txt does not
# fire the next yt-dlp process immediately after the previous one.
YTDLP_DATE_BATCH_DELAY_SECONDS = max(0.0, _env_float("YTDLP_DATE_BATCH_DELAY_SECONDS", 5.0))
# Seconds yt-dlp waits between its own HTTP requests when YTDLP_SLEEP_REQUESTS is unset.
YTDLP_SLEEP_REQUESTS_DEFAULT = 5.0
# Sleep before each caption API in a channel batch. Unset → same as REQUEST_DELAY_SECONDS.
CAPTION_DELAY_SECONDS = max(
    0.0,
    _env_float("CAPTION_DELAY_SECONDS", REQUEST_DELAY_SECONDS),
)
MAX_RETRIES = max(0, _env_int("MAX_RETRIES", 5))
# Caption timedtext retries (attempts = this + 1). Independent of Groq/OpenRouter MAX_RETRIES.
CAPTION_MAX_RETRIES = max(0, min(8, _env_int("CAPTION_MAX_RETRIES", 4)))
CAPTION_BACKOFF_MIN = max(1.0, _env_float("CAPTION_BACKOFF_MIN_SECONDS", 15.0))
CAPTION_BACKOFF_MAX = max(CAPTION_BACKOFF_MIN, _env_float("CAPTION_BACKOFF_MAX_SECONDS", 120.0))
# Skip videos longer than this (seconds = minutes * 60). Unknown duration is not skipped.
MAX_VIDEO_MINUTES = max(1, _env_int("MAX_VIDEO_MINUTES", 90))
# DEFAULT_LOOKBACK_DAYS is defined in token_usage so the IST window helpers and the
# --days default cannot drift apart. Default 1 day.


def effective_max_words_single_pass() -> int:
    from llm_client import active_backend

    if active_backend() == "ollama":
        return max(500, OLLAMA_MAX_WORDS_SINGLE_PASS)
    return max(500, MAX_WORDS_SINGLE_PASS)


def summary_body_word_floor(transcript_words: int) -> int:
    """Minimum summary body words: max(125, ceil(transcript_words / 20)).

    A 12k-word transcript → 600; a 2k-word video stays at the 125 floor.
    """
    n = max(0, int(transcript_words or 0))
    return max(125, math.ceil(n / 20) if n else 125)


def bullet_target(word_count: int, *, reduce: bool = False) -> int:
    """Inject a single integer. A 2B cannot judge duration from an unpunctuated transcript.

    20–40 min videos get more bullets so the word floor is reachable without filler.
    """
    minutes = (word_count or 0) / 130.0
    floor = summary_body_word_floor(word_count)
    from_floor = max(4, math.ceil(floor / 32))
    if minutes < 8:
        n = 6
    elif minutes < 20:
        n = 8
    elif minutes < 40:
        n = 12
    elif minutes < 60:
        n = 16
    else:
        n = 20
    n = max(n, from_floor)
    hard_cap = max(
        MAX_KEY_POINTS_LONG if reduce else MAX_KEY_POINTS_SINGLE,
        24 if reduce else 20,
    )
    return min(hard_cap, n)


def single_pass_user(title: str, channel: str, n_bullets: int, transcript: str) -> str:
    floor = summary_body_word_floor(len((transcript or "").split()))
    return (
        f"Video title: {title}\n"
        f"Channel: {channel}\n"
        f"Write exactly {n_bullets} bullets and at most {MAX_TAGS} tags.\n"
        f"Write at least {floor} words in the TL;DR plus Key points "
        f"(cover arguments and figures; do not pad with filler).\n"
        f"\n"
        f"Transcript:\n{transcript}"
    )


def reduce_user(
    title: str,
    channel: str,
    n_bullets: int,
    chunk_blocks: str,
    *,
    transcript_words: int = 0,
) -> str:
    floor = summary_body_word_floor(transcript_words or len((chunk_blocks or "").split()))
    return (
        f"Video title: {title}\n"
        f"Channel: {channel}\n"
        f"Write exactly {n_bullets} bullets and at most {MAX_TAGS} tags.\n"
        f"Write at least {floor} words in the TL;DR plus Key points "
        f"(cover arguments and figures; do not pad with filler).\n"
        f"\n"
        f"{REDUCE_USER_PREFIX}"
        f"{chunk_blocks}"
    )


def finalize_summary(body: str, source_text: str, *, origin: str = "", retry_fn=None) -> str:
    n = bullet_target(len((source_text or "").split()))
    guarded = apply_summary_guard(
        body,
        source_text,
        n,
        retry_fn=retry_fn,
        log=lambda m: log(f"WARNING {m}"),
    )
    return normalize_summary_body(guarded, origin=origin)


def chat(
    system: str,
    user: str,
    model: str,
    max_tokens: int | None = None,
    temperature: float | None = None,
    json_mode: bool = False,
    format: dict | str | None = None,
) -> str:
    try:
        return llm_chat(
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
        raise SummarizerError(str(e)) from e


# --------------------------------- helpers ---------------------------------- #

def extract_video_id(url_or_id: str) -> str:
    s = url_or_id.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    for pattern in (
        r"(?:youtu\.be/)([A-Za-z0-9_-]{11})",
        r"(?:v=|/v/|/embed/|/e/|/shorts/|/live/)([A-Za-z0-9_-]{11})",
    ):
        m = re.search(pattern, s)
        if m:
            return m.group(1)
    raise SummarizerError(f"Couldn't extract an 11-char video ID from: {url_or_id!r}")


def is_channel_target(url_or_id: str) -> bool:
    """True for channel URLs / @handles; false for watch URLs, playlists, raw video IDs."""
    s = url_or_id.strip()
    if is_playlist_target(s):
        return False
    if re.fullmatch(r"@[A-Za-z0-9._-]+", s):
        return True
    lower = s.lower()
    return any(token in lower for token in ("/@", "/channel/", "/c/", "/user/"))


def is_playlist_target(url_or_id: str) -> bool:
    """True only for a /playlist?list=ID URL.

    A watch URL that merely carries `&list=` is a single video: YouTube adds that
    param whenever a video is opened from a playlist, and treating it as a playlist
    would silently summarize dozens of unrelated videos.
    """
    return playlist_id(url_or_id) is not None


def playlist_id(url_or_id: str) -> str | None:
    """Playlist id from a /playlist?list=ID URL, else None."""
    s = url_or_id.strip()
    if not re.search(r"(?:^|[./])youtube\.com/playlist\b", s, re.I):
        return None
    m = re.search(r"[?&]list=([A-Za-z0-9_-]+)", s)
    return m.group(1) if m else None


def playlist_url(url_or_id: str) -> str:
    """Canonical playlist URL for yt-dlp (drops index/&v= noise)."""
    pid = playlist_id(url_or_id)
    if not pid:
        raise SummarizerError(f"Not a playlist URL: {url_or_id!r}")
    return f"https://www.youtube.com/playlist?list={pid}"


def is_listing_target(url_or_id: str) -> bool:
    """True for anything that lists many videos: a channel or a playlist."""
    return is_channel_target(url_or_id) or is_playlist_target(url_or_id)


def channel_videos_tab_url(url_or_handle: str) -> str:
    s = url_or_handle.strip()
    if is_playlist_target(s):
        # Stripping the query would leave youtube.com/playlist/videos, which 404s.
        raise SummarizerError(
            f"Playlist URL must be listed directly, not via a /videos tab: {url_or_handle!r}"
        )
    if re.fullmatch(r"@[A-Za-z0-9._-]+", s):
        s = f"https://www.youtube.com/{s}"
    s = s.split("?")[0].split("#")[0].rstrip("/")
    s = re.sub(
        r"/(videos|shorts|streams|featured|live|playlists|community|about)$",
        "",
        s,
        flags=re.I,
    )
    return s + "/videos"


def sanitize_folder_name(name: str) -> str:
    """Windows-safe directory name derived from a handle or channel title."""
    s = (name or "").strip()
    s = s.replace("\u00a0", " ")
    s = _WIN_INVALID.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    s = s[:80] or "channel"
    if s.upper() in _WIN_RESERVED:
        s = f"_{s}"
    return s


def norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def channel_slug(url_or_handle: str) -> str:
    """Folder name from @handle / URL; falls back to a sanitized remnant.

    For a playlist this is only the offline fallback (the playlist id). The real
    folder is named after the playlist title, which needs a yt-dlp lookup —
    see `playlist_folder_name` and the `.playlist.json` marker.
    """
    s = url_or_handle.strip()
    pid = playlist_id(s)
    if pid:
        return sanitize_folder_name(pid)
    if re.fullmatch(r"@[A-Za-z0-9._-]+", s):
        return sanitize_folder_name(s[1:])
    m = re.search(r"youtube\.com/@([^/?#]+)", s, re.I)
    if m:
        return sanitize_folder_name(m.group(1))
    m = re.search(r"/channel/([^/?#]+)", s, re.I)
    if m:
        return sanitize_folder_name(m.group(1))
    m = re.search(r"/c/([^/?#]+)", s, re.I)
    if m:
        return sanitize_folder_name(m.group(1))
    m = re.search(r"/user/([^/?#]+)", s, re.I)
    if m:
        return sanitize_folder_name(m.group(1))
    return sanitize_folder_name(s)


def parse_channels_file(path: Path) -> list[str]:
    if not path.is_file():
        raise SummarizerError(f"Channels file not found: {path}")
    channels: list[str] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        channels.append(line)
    if not channels:
        raise SummarizerError(f"No channels listed in {path}")
    return channels


_YTDLP_AUTH_LOGGED = False


def _ytdlp_cookies_configured() -> bool:
    return bool(
        (os.getenv("YTDLP_COOKIES_FILE") or "").strip()
        or (os.getenv("YTDLP_COOKIES_FROM_BROWSER") or "").strip()
    )


def _ytdlp_cookies_file_path() -> Path | None:
    raw = (os.getenv("YTDLP_COOKIES_FILE") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    return path


def _ytdlp_cookie_args() -> list[str]:
    """Pass the operator's own YouTube cookies to yt-dlp (bot-check workaround).

    `YTDLP_COOKIES_FILE` wins over `YTDLP_COOKIES_FROM_BROWSER` so a Netscape
    cookies.txt can be used even if the browser var is still set (Edge/Chrome
    DPAPI often fails from Task Scheduler / Cursor; yt-dlp #10927). Cookies
    stay local — never commit a cookies.txt.
    """
    cookie_file = _ytdlp_cookies_file_path()
    if cookie_file is not None:
        if not cookie_file.is_file():
            raise SummarizerError(
                f"YTDLP_COOKIES_FILE is set but not found: {cookie_file}. "
                "Export cookies locally; never commit cookies.txt."
            )
        return ["--cookies", str(cookie_file)]
    browser = (os.getenv("YTDLP_COOKIES_FROM_BROWSER") or "").strip()
    if browser:
        return ["--cookies-from-browser", browser]
    return []


def _ytdlp_sleep_args() -> list[str]:
    """`--sleep-requests` for every yt-dlp call. Unset uses a few seconds; 0 disables."""
    raw = (os.getenv("YTDLP_SLEEP_REQUESTS") or "").strip()
    if not raw:
        seconds = YTDLP_SLEEP_REQUESTS_DEFAULT
    else:
        try:
            seconds = float(raw)
        except ValueError:
            return []
    if seconds <= 0:
        return []
    text = str(int(seconds)) if seconds == int(seconds) else str(seconds)
    return ["--sleep-requests", text]


def _ytdlp_auth_args() -> list[str]:
    """Cookie + optional pacing flags prepended to every yt-dlp invocation."""
    global _YTDLP_AUTH_LOGGED
    args = [*_ytdlp_cookie_args(), *_ytdlp_sleep_args()]
    if args and not _YTDLP_AUTH_LOGGED:
        _YTDLP_AUTH_LOGGED = True
        if "--cookies" in args:
            log(f"yt-dlp using --cookies {args[args.index('--cookies') + 1]}")
        elif "--cookies-from-browser" in args:
            browser = args[args.index("--cookies-from-browser") + 1]
            log(f"yt-dlp using --cookies-from-browser {browser}")
        if "--sleep-requests" in args:
            log(f"yt-dlp --sleep-requests {args[args.index('--sleep-requests') + 1]}s")
    return args


def _annotate_ytdlp_error(err: str) -> str:
    blob = (err or "").lower()
    if "failed to decrypt with dpapi" in blob or (
        "dpapi" in blob and "decrypt" in blob
    ):
        return (err or "") + (
            "\nChrome/Edge cookie DB is DPAPI-encrypted; Cursor/Task Scheduler "
            "often cannot unwrap it. Export Netscape cookies.txt locally, set "
            "YTDLP_COOKIES_FILE=cookies.txt, and comment out "
            "YTDLP_COOKIES_FROM_BROWSER (file wins if both are set). "
            "See docs/OPERATIONS.md."
        )
    if "sign in to confirm" not in blob and "not a bot" not in blob:
        return err
    if _ytdlp_cookies_configured():
        hint = (
            "\nCookies were passed but YouTube still treated this IP as a bot. "
            "Use a browser that is logged into YouTube, close it first on Windows "
            "(Chrome locks the cookie DB), prefer YTDLP_COOKIES_FILE=cookies.txt "
            "over Edge/Chrome --cookies-from-browser (DPAPI), update yt-dlp "
            "(`python -m yt_dlp -U`), or raise YTDLP_SLEEP_REQUESTS "
            "(default 5) and YTDLP_DATE_BATCH_DELAY_SECONDS (default 5)."
        )
    else:
        hint = (
            "\nSet YTDLP_COOKIES_FILE=cookies.txt (recommended on Windows; avoids "
            "DPAPI) or YTDLP_COOKIES_FROM_BROWSER=firefox (or edge/chrome from an "
            "interactive session) in .env. See env.example and docs/OPERATIONS.md."
        )
    return (err or "") + hint


def _run_yt_dlp(args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "yt_dlp", *_ytdlp_auth_args(), *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        proc.stderr = _annotate_ytdlp_error(proc.stderr or "")
    return proc


def _parse_duration_seconds(raw: str) -> int | None:
    """yt-dlp %(duration)s is seconds, or NA/empty when unknown."""
    s = (raw or "").strip()
    if not s or s.lower() in ("na", "none", "null", "nan"):
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    if val < 0:
        return None
    return int(val)


def fetch_duration_seconds(video_id: str) -> int | None:
    """Fetch duration via yt-dlp metadata only (no download)."""
    proc = _run_yt_dlp([
        "--skip-download",
        "--no-playlist",
        "--no-warnings",
        "--print", "%(duration)s",
        f"https://www.youtube.com/watch?v={video_id}",
    ])
    if proc.returncode != 0 and not (proc.stdout or "").strip():
        err = (proc.stderr or "").strip()[-400:]
        log(f"Could not fetch duration for {video_id}: {err or 'yt-dlp failed'}")
        return None
    for line in (proc.stdout or "").splitlines():
        dur = _parse_duration_seconds(line)
        if dur is not None:
            return dur
        if line.strip():
            # Printed NA / none — treat as unknown rather than keep scanning.
            break
    return None


def resolve_duration_seconds(video_id: str, known: int | None) -> int | None:
    if known is not None:
        return known
    log(f"Duration unknown for {video_id}; fetching yt-dlp metadata ...")
    return fetch_duration_seconds(video_id)


def duration_too_long(duration_s: int | None, max_minutes: int) -> bool:
    """True only when duration is known and exceeds the threshold."""
    if duration_s is None:
        return False
    return duration_s > max(1, max_minutes) * 60


def skip_too_long_reason(
    video_id: str,
    known_duration: int | None,
    max_minutes: int,
    title: str = "",
) -> tuple[int | None, str | None]:
    """Return (duration_seconds, skip_reason).

    skip_reason is set only when duration is known and exceeds max_minutes.
    Missing duration: try yt-dlp. If still unknown, warn and do not skip.
    """
    duration_s = resolve_duration_seconds(video_id, known_duration)
    if duration_s is None:
        log(
            f"WARNING: duration still unknown for {video_id}; "
            f"not skipping (only skip when known >{max_minutes} min)"
        )
        return None, None
    if duration_too_long(duration_s, max_minutes):
        mins = duration_s / 60.0
        extra = f" {title}" if title else ""
        return duration_s, f"too long ({mins:.0f} min > {max_minutes} min){extra}"
    return duration_s, None


def _parse_upload_dt(timestamp: str, upload_date: str) -> datetime | None:
    ts = (timestamp or "").strip()
    if ts and ts.lower() not in ("na", "none", "null"):
        try:
            return datetime.fromtimestamp(int(float(ts)), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            pass
    day = (upload_date or "").strip()
    if day and day.lower() not in ("na", "none", "null") and re.fullmatch(r"\d{8}", day):
        try:
            return datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _in_window(dt: datetime, cutoff: datetime, used_timestamp: bool) -> bool:
    if used_timestamp:
        return dt >= cutoff
    return dt.date() >= cutoff.date()


def _flat_channel_entries(videos_url: str, limit: int) -> list[dict]:
    proc = _run_yt_dlp([
        "--flat-playlist",
        "--playlist-end", str(limit),
        "--dump-json",
        "--no-warnings",
        videos_url,
    ])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise SummarizerError(f"yt-dlp failed to list videos for {videos_url}:\n{err}")
    entries = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def _fetch_upload_meta(video_ids: list[str]) -> dict[str, dict]:
    """id -> {dt, used_timestamp, title, live_status, duration} for a batch of videos."""
    if not video_ids:
        return {}
    urls = [f"https://www.youtube.com/watch?v={vid}" for vid in video_ids]
    proc = _run_yt_dlp([
        "--skip-download",
        "--no-playlist",
        "--no-warnings",
        "--print",
        "%(id)s\t%(timestamp)s\t%(upload_date)s\t%(live_status)s\t%(duration)s\t%(title)s",
        *urls,
    ])
    if proc.returncode != 0 and not proc.stdout.strip():
        err = (proc.stderr or "").strip()[-800:]
        raise SummarizerError(f"yt-dlp failed to fetch upload dates:\n{err}")
    out: dict[str, dict] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 5)
        if len(parts) < 3:
            continue
        vid, ts, upload_date = parts[0], parts[1], parts[2]
        live_status = parts[3] if len(parts) > 3 else ""
        duration_raw = parts[4] if len(parts) > 4 else ""
        title = parts[5] if len(parts) > 5 else ""
        used_timestamp = bool(ts and ts.strip().lower() not in ("na", "none", "null"))
        dt = _parse_upload_dt(ts, upload_date)
        if dt is None:
            log(f"No upload date for {vid}; skipping it in the date filter.")
            continue
        out[vid] = {
            "dt": dt,
            "used_timestamp": used_timestamp,
            "title": title,
            "live_status": live_status.strip().lower(),
            "duration": _parse_duration_seconds(duration_raw),
        }
    return out


def _log_listing_window(days: int, window: tuple[datetime, datetime] | None) -> datetime:
    """Log the active window and return the UTC cutoff for the legacy `--days` path."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    if window is not None:
        start, end = window
        log(
            f"IST listing window: {as_ist(start).strftime('%Y-%m-%d %H:%M')} "
            f"<= t < {as_ist(end).strftime('%Y-%m-%d %H:%M')} Asia/Kolkata"
        )
    else:
        log(
            f"Date cutoff: {cutoff.strftime('%Y-%m-%d %H:%M:%S')} UTC "
            f"(now {now.strftime('%Y-%m-%d %H:%M:%S')} UTC, last {days} days)"
        )
    return cutoff


def _entry_ids_and_titles(entries: list[dict]) -> tuple[list[str], dict[str, str]]:
    ids: list[str] = []
    titles: dict[str, str] = {}
    for entry in entries:
        vid = entry.get("id")
        if not vid:
            continue
        ids.append(vid)
        titles[vid] = entry.get("title") or ""
    return ids, titles


def _match_videos_in_window(
    ids: list[str],
    titles: dict[str, str],
    days: int,
    window: tuple[datetime, datetime] | None,
    cutoff: datetime,
    *,
    newest_first: bool,
) -> list[dict]:
    """Fetch upload dates in batches and keep the entries inside the window.

    `newest_first` lets a channel /videos listing stop at the first too-old video.
    A playlist is in curator order, so every inspected entry must be checked.
    """
    newest: dict | None = None
    matched: list[dict] = []
    past_cutoff = False
    for i in range(0, len(ids), CHANNEL_DATE_BATCH):
        if past_cutoff:
            break
        batch = ids[i:i + CHANNEL_DATE_BATCH]
        if YTDLP_DATE_BATCH_DELAY_SECONDS > 0:
            log(
                f"Waiting {YTDLP_DATE_BATCH_DELAY_SECONDS:g}s before upload-date fetch "
                f"({i + 1}-{i + len(batch)} of {len(ids)}) ..."
            )
            time.sleep(YTDLP_DATE_BATCH_DELAY_SECONDS)
        log(f"Fetching upload dates for {len(batch)} video(s) "
            f"({i + 1}-{i + len(batch)} of {len(ids)} listed) ...")
        meta = _fetch_upload_meta(batch)
        for vid in batch:
            info = meta.get(vid)
            if not info:
                continue
            if newest is None or info["dt"] > newest["dt"]:
                newest = {"id": vid, "dt": info["dt"], "title": info["title"] or titles.get(vid, "")}
            live = info["live_status"]
            if live in ("is_live", "is_upcoming"):
                log(f"Skipping live/upcoming: {vid}")
                continue
            hit = {
                "id": vid,
                "title": info["title"] or titles.get(vid, vid),
                "dt": info["dt"],
                "duration": info.get("duration"),
            }
            if window is not None:
                place = in_ist_window(info["dt"], window[0], window[1])
                if place == "too_new":
                    # Newest-first listing: today's IST uploads sit above the window.
                    continue
                if place == "in":
                    matched.append(hit)
                    continue
                if newest_first:
                    past_cutoff = True
                    break
                continue
            if _in_window(info["dt"], cutoff, info["used_timestamp"]):
                matched.append(hit)
            elif newest_first:
                # /videos is newest-first; older than cutoff means the rest are older too.
                past_cutoff = True
                break

    if newest:
        log(
            f"Newest video seen: {newest['title']!r} "
            f"({as_ist(newest['dt']).strftime('%Y-%m-%d %H:%M:%S')} IST) id={newest['id']}"
        )
    else:
        log("Could not resolve an upload date for any inspected video.")

    if window is not None:
        log(f"{len(matched)} video(s) in the IST content-day window")
    else:
        log(f"{len(matched)} video(s) in the last {days} days")
    for v in matched:
        dur = v.get("duration")
        dur_s = f"{dur // 60}m" if isinstance(dur, int) else "?"
        log(f"  {as_ist(v['dt']).strftime('%Y-%m-%d')}  {v['id']}  {dur_s}  {v['title']}")
    return matched


def list_recent_channel_videos(
    url_or_handle: str,
    days: int,
    *,
    window: tuple[datetime, datetime] | None = None,
) -> list[dict]:
    """Return videos from the channel /videos tab in a date window.

    `window` is [start, end) compared in Asia/Kolkata (daily job).
    Without `window`, keep the legacy UTC rolling `--days` lookback.
    """
    videos_url = channel_videos_tab_url(url_or_handle)
    log(f"Listing channel videos from {videos_url} (inspecting up to {CHANNEL_INSPECT_LIMIT})")
    entries = _flat_channel_entries(videos_url, CHANNEL_INSPECT_LIMIT)
    if not entries:
        raise SummarizerError(f"yt-dlp returned no videos for {videos_url}")
    cutoff = _log_listing_window(days, window)
    ids, titles = _entry_ids_and_titles(entries)
    return _match_videos_in_window(ids, titles, days, window, cutoff, newest_first=True)


def playlist_title_from_entries(entries: list[dict]) -> str:
    for entry in entries:
        for key in ("playlist_title", "playlist"):
            title = str(entry.get(key) or "").strip()
            if title and title.lower() not in ("na", "none", "null"):
                return title
    return ""


def playlist_folder_name(pid: str, title: str) -> str:
    """Sanitized playlist title, or the playlist id when the title is unavailable."""
    if title.strip():
        return sanitize_folder_name(title)
    log(f"WARNING: no playlist title for {pid}; using the playlist id as the folder name.")
    return sanitize_folder_name(pid)


def list_recent_playlist_videos(
    url: str,
    days: int,
    *,
    window: tuple[datetime, datetime] | None = None,
) -> tuple[list[dict], str]:
    """Return (videos in the date window, playlist title) for a /playlist?list=ID URL.

    Entries are date-filtered exactly like a channel: a video only counts if its
    own upload date is inside the window, never because it was added to the
    playlist recently. Playlists are in curator order rather than newest-first,
    so every entry up to CHANNEL_INSPECT_LIMIT is checked (no early break).
    """
    pid = playlist_id(url)
    if not pid:
        raise SummarizerError(f"Not a playlist URL: {url!r}")
    listing_url = playlist_url(url)
    log(f"Listing playlist videos from {listing_url} (inspecting up to {CHANNEL_INSPECT_LIMIT})")
    entries = _flat_channel_entries(listing_url, CHANNEL_INSPECT_LIMIT)
    title = playlist_title_from_entries(entries)
    if not entries:
        raise SummarizerError(f"yt-dlp returned no videos for {listing_url}")
    log(f"Playlist title: {title or '(unavailable)'}")
    cutoff = _log_listing_window(days, window)
    ids, titles = _entry_ids_and_titles(entries)
    matched = _match_videos_in_window(ids, titles, days, window, cutoff, newest_first=False)
    return matched, title


def fetch_metadata(video_id: str) -> dict:
    """Lightweight title/author lookup via YouTube's public oEmbed endpoint (no auth)."""
    try:
        r = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
            timeout=15,
        )
        if r.ok:
            j = r.json()
            return {"title": j.get("title", ""), "author": j.get("author_name", "")}
    except requests.RequestException:
        pass
    return {"title": "", "author": ""}


# ------------------------- local summaries / skip --------------------------- #

def video_id_from_summary_file(path: Path) -> str | None:
    m = _YT_ID_IN_NAME.search(path.name)
    if m:
        return m.group(1)
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:2500]
    except OSError:
        return None
    m = _YT_URL_ID.search(head)
    return m.group(1) if m else None


def author_from_summary_file(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
    except OSError:
        return ""
    if not lines:
        return ""
    line = lines[0]
    if " - " in line:
        return line.rsplit(" - ", 1)[-1].strip()
    return ""


def title_from_summary_header(path: Path) -> str:
    try:
        line = path.read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return path.stem
    line = re.sub(r"^[^\w]+", "", line).strip()
    if " - " in line:
        line = line.rsplit(" - ", 1)[0].strip()
    return line or path.stem


def _strip_summary_file_header(lines: list[str]) -> list[str]:
    """Drop the fixed 3-line header written by `save_summary_from_transcript`.

    Matched on the header's known shape (title / watch URL / `(summary via ...)`)
    instead of anchoring on a section name, so the model body below survives no
    matter which order the model emitted its sections in.
    """
    i = 0
    consumed = 0
    while i < len(lines) and consumed < SUMMARY_HEADER_LINES:
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if (
            _HEADER_TITLE_LINE.match(s)
            or _HEADER_URL_LINE.match(s)
            or _HEADER_SOURCE_LINE.match(s)
        ):
            i += 1
            consumed += 1
            continue
        break
    return lines[i:]


def summary_body_problems(body: str) -> list[str]:
    """Ways `body` deviates from the FINAL_SYSTEM output contract (never fatal)."""
    lines = body.split("\n")
    tldr_at = next(
        (i for i, line in enumerate(lines) if _TLDR_LINE.match(line.strip())), None
    )
    problems: list[str] = []
    if tldr_at is None:
        problems.append("missing 'TL;DR:'")
    else:
        above = sum(1 for line in lines[:tldr_at] if line.strip())
        if above:
            problems.append(
                f"{above} line(s) of content above the TL;DR line (sections out of order)"
            )
    if not any(_KEY_POINTS_LINE.match(line.strip()) for line in lines):
        problems.append("missing 'Key points:'")
    return problems


def _summary_blocks(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Group body lines into ordered (kind, lines) blocks.

    Kinds: tldr, key_points, tags, entities, note, other. `Tags:` and `Entities:`
    are single-line blocks on purpose — absorbing a following prose line into them
    would corrupt the field, so that line starts an `other` block instead.
    """
    blocks: list[tuple[str, list[str]]] = []
    open_kind = ""

    def start(kind: str, line: str) -> None:
        nonlocal open_kind
        blocks.append((kind, [line]))
        open_kind = kind

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            if open_kind == "other":
                open_kind = ""
            continue
        stripped = line.strip()
        if _TLDR_LINE.match(stripped):
            start("tldr", stripped)
        elif _KEY_POINTS_LINE.match(stripped):
            start("key_points", stripped)
        elif _BULLET_LINE.match(stripped):
            if open_kind == "key_points":
                blocks[-1][1].append(stripped)
            else:
                start("key_points", stripped)
        elif _TAGS_LINE.match(stripped):
            start("tags", stripped)
            open_kind = ""
        elif _ENTITIES_LINE.match(stripped):
            start("entities", stripped)
            open_kind = ""
        elif _NOTE_LINE.match(stripped):
            start("note", stripped)
        elif open_kind in ("tldr", "key_points", "note", "other"):
            blocks[-1][1].append(stripped)
        else:
            start("other", stripped)
    return blocks


def _normalize_tag(raw: str) -> str:
    tag = raw.strip().strip("`*_").strip()
    tag = tag.lstrip("#").strip()
    tag = re.sub(r"^[\s\-\u2013\u2014]+", "", tag)
    tag = re.sub(r"[\s.,;:]+$", "", tag)
    tag = re.sub(r"\s+", "-", tag.lower())
    return re.sub(r"-{2,}", "-", tag).strip("-")


def _normalize_tags_line(line: str, changes: list[str]) -> str:
    m = _TAGS_LINE.match(line)
    raw_tags = [t for t in re.split(r"[,;|]", m.group(1) if m else "") if t.strip()]
    seen: dict[str, str] = {}
    changed = 0
    for raw in raw_tags:
        tag = _normalize_tag(raw)
        if not tag:
            continue
        if tag != raw.strip():
            changed += 1
        seen.setdefault(tag, tag)
    tags = list(seen)
    if changed:
        changes.append(f"rewrote {changed} tag(s) to lowercase/hyphenated form")
    dupes = len([t for t in raw_tags if _normalize_tag(t)]) - len(tags)
    if dupes > 0:
        changes.append(f"dropped {dupes} duplicate tag(s)")
    if len(tags) > MAX_TAGS:
        changes.append(f"capped tags {len(tags)} -> {MAX_TAGS}")
        tags = tags[:MAX_TAGS]
    return "Tags: " + ", ".join(tags)


def _normalize_entities_line(line: str, changes: list[str]) -> str:
    m = _ENTITIES_LINE.match(line)
    value = m.group(1).strip() if m else ""
    if not value or value.lower().rstrip(".") in ("none", "n/a"):
        return "Entities: none"
    seen: dict[str, str] = {}
    total = 0
    for raw in value.split(","):
        name = raw.strip().strip("`*_").strip()
        if not name:
            continue
        total += 1
        seen.setdefault(name.casefold(), name)
    dupes = total - len(seen)
    if dupes > 0:
        changes.append(f"dropped {dupes} duplicate entity/entities")
    return "Entities: " + ", ".join(seen.values())


def _filter_self_promo(bullets: list[str], changes: list[str]) -> list[str]:
    kept, dropped = [], []
    for bullet in bullets:
        if any(p.search(bullet) for p in _SELF_PROMO_BULLET):
            dropped.append(bullet)
        else:
            kept.append(bullet)
    if not dropped:
        return bullets
    if len(kept) < 2 or len(dropped) > max(1, int(len(bullets) * _SELF_PROMO_MAX_SHARE)):
        changes.append(
            f"self-promo filter matched {len(dropped)}/{len(bullets)} bullet(s) — "
            "too many to be boilerplate, so all bullets were kept"
        )
        return bullets
    preview = "; ".join(b[:70] for b in dropped)
    changes.append(f"dropped {len(dropped)} self-promo bullet(s): {preview}")
    return kept


def normalize_summary_body(body: str, *, origin: str = "") -> str:
    """Force a model summary onto the FINAL_SYSTEM contract before it is saved.

    Deterministic where prompting is not: sections are reordered to
    TL;DR -> Key points -> Tags -> Entities, a missing `Key points:` header is
    inserted, tags are lowercased/hyphenated/deduped/capped, entities are deduped
    case-insensitively but kept verbatim, and unambiguous self-promo bullets are
    dropped. Every change is logged so the mutation is never silent.
    """
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    blocks = _summary_blocks(text.split("\n"))
    if not blocks:
        return text
    changes: list[str] = []

    order = {"tldr": 0, "key_points": 1, "tags": 2, "entities": 3, "note": 4, "other": 5}
    seen_order = [k for k, _ in blocks if k in ("tldr", "key_points", "tags", "entities")]
    canonical = [k for k in ("tldr", "key_points", "tags", "entities") if k in seen_order]
    deduped = [k for i, k in enumerate(seen_order) if i == 0 or k != seen_order[i - 1]]
    if deduped != canonical:
        changes.append(
            "reordered sections to TL;DR -> Key points -> Tags -> Entities "
            f"(model emitted {' -> '.join(deduped) or 'nothing recognizable'})"
        )

    grouped: dict[str, list[str]] = {}
    for kind, lines in blocks:
        grouped.setdefault(kind, []).extend(lines)

    out: list[str] = []
    for kind in sorted(grouped, key=lambda k: order.get(k, 9)):
        lines = grouped[kind]
        if kind == "key_points":
            header = [l for l in lines if _KEY_POINTS_LINE.match(l)]
            rest = [l for l in lines if not _KEY_POINTS_LINE.match(l)]
            bullets = [l for l in rest if _BULLET_LINE.match(l)]
            other = [l for l in rest if not _BULLET_LINE.match(l)]
            if not header:
                changes.append("inserted the missing 'Key points:' header")
            if bullets:
                bullets = _filter_self_promo(bullets, changes)
            if not bullets and not other:
                continue
            out.append("Key points:")
            out.extend(bullets + other)
        elif kind == "tags":
            out.append(_normalize_tags_line(lines[0], changes))
            if len(lines) > 1:
                out.extend(lines[1:])
        elif kind == "entities":
            out.append(_normalize_entities_line(lines[0], changes))
            if len(lines) > 1:
                out.extend(lines[1:])
        else:
            if kind == "other":
                changes.append(
                    f"moved {len(lines)} unlabelled line(s) below the four sections"
                )
            out.extend(lines)
        # Tags and Entities are adjacent lines in the contract template; every
        # other section is separated by a blank line.
        if kind != "tags":
            out.append("")

    rebuilt = "\n".join(out).strip()
    if changes:
        where = f" in {origin}" if origin else ""
        detail = f"normalized summary body{where}: " + "; ".join(changes)
        log(f"WARNING {detail}")
        append_runtime_error("yt_summarize", detail)
    return rebuilt


def extract_tldr_key_points(text: str, *, origin: str = "") -> str:
    """Return the model body of a saved summary, with only the file header removed.

    Order-insensitive on purpose: TL;DR, `Key points:`, bullets, `Tags:`,
    `Entities:`, and any `NOTE:` line are all kept wherever they appear. A body
    that breaks the prompt's contract is logged loudly and still returned whole,
    so a formatting slip can never silently shrink the digest.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    body = "\n".join(_strip_summary_file_header(normalized.split("\n"))).strip()
    if not body:
        return ""
    problems = summary_body_problems(body)
    if problems:
        where = f" in {origin}" if origin else ""
        detail = (
            f"summary body off-contract{where}: {'; '.join(problems)} "
            f"— keeping all {len(body.splitlines())} body line(s)"
        )
        log(f"WARNING {detail}")
        append_runtime_error("yt_summarize", detail)
    return body


def summary_filename(title: str, video_id: str, when: datetime | None = None) -> str:
    stamp = as_ist(when or datetime.now(timezone.utc)).strftime("%Y%m%d")
    safe = re.sub(r"[^\w\- ]+", "", title).strip().replace(" ", "_")[:50] or "summary"
    return f"{stamp}_{safe}_{video_id}.md"


def _date_prefix_from_name(name: str) -> datetime | None:
    m = re.match(r"(\d{8})_", name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").replace(tzinfo=IST)
    except ValueError:
        return None


def channel_dir_for(save_root: Path, slug: str) -> Path:
    return Path(save_root) / sanitize_folder_name(slug)


# Written into a playlist's summaries folder so later runs (and digest-only runs,
# which never call yt-dlp) can map a playlist id back to its title-named folder.
PLAYLIST_MARKER = ".playlist.json"


def write_playlist_marker(folder: Path, pid: str, title: str, url: str) -> None:
    payload = {"playlist_id": pid, "playlist_title": title, "url": url}
    try:
        (folder / PLAYLIST_MARKER).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as e:
        log(f"Could not write {PLAYLIST_MARKER} in {folder}: {e}")


def read_playlist_marker(folder: Path) -> dict | None:
    path = Path(folder) / PLAYLIST_MARKER
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def is_playlist_folder(folder: Path) -> bool:
    return (Path(folder) / PLAYLIST_MARKER).is_file()


def find_playlist_folder(save_root: Path, pid: str) -> Path | None:
    root = Path(save_root)
    if not root.is_dir():
        return None
    for path in sorted(root.iterdir()):
        if not path.is_dir():
            continue
        marker = read_playlist_marker(path)
        if marker and str(marker.get("playlist_id") or "") == pid:
            return path
    return None


def relocate_summary(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if src.resolve() == dest.resolve():
            return dest
    except OSError:
        if src == dest:
            return dest
    if dest.exists():
        log(f"Keeping existing {dest}; leftover copy remains at {src}")
        return dest
    shutil.move(str(src), str(dest))
    log(f"Moved existing summary {src.name} -> {dest}")
    return dest


def ensure_in_channel_dir(src: Path, channel_dir: Path, video_id: str, title: str) -> Path:
    when = _date_prefix_from_name(src.name)
    dest = channel_dir / summary_filename(title or title_from_summary_header(src), video_id, when)
    return relocate_summary(src, dest)


def migrate_legacy_summaries(save_root: Path, channel_dir: Path, channel_slug_name: str) -> int:
    """Move flat summaries/ files for this channel into summaries/<slug>/ (no API)."""
    if not save_root.is_dir():
        return 0
    target = norm_key(channel_slug_name)
    moved = 0
    for path in sorted(save_root.glob("*.md")):
        if not path.is_file():
            continue
        author = author_from_summary_file(path)
        if not author or norm_key(author) != target:
            continue
        vid = video_id_from_summary_file(path)
        if not vid:
            log(f"Legacy file {path.name} looks like {channel_slug_name} but has no video id; leaving it.")
            continue
        title = title_from_summary_header(path)
        ensure_in_channel_dir(path, channel_dir, vid, title)
        moved += 1
    if moved:
        log(f"Migrated {moved} existing summary file(s) into {channel_dir}")
    return moved


def find_existing_summary(video_id: str, channel_dir: Path, save_root: Path) -> Path | None:
    folders = []
    if channel_dir.is_dir():
        folders.append(channel_dir)
    if save_root.is_dir() and save_root.resolve() != channel_dir.resolve():
        folders.append(save_root)
    for folder in folders:
        for path in folder.glob("*.md"):
            if not path.is_file():
                continue
            if video_id_from_summary_file(path) == video_id:
                return path
    return None


def find_summary_in_other_folders(
    video_id: str,
    save_root: Path,
    channel_dir: Path,
) -> Path | None:
    """Same video id already summarized under a different source folder.

    A playlist and one of the channels can both list the same video. The file is
    left where it is — the first source to summarize it owns it.
    """
    root = Path(save_root)
    if not root.is_dir():
        return None
    try:
        skip = channel_dir.resolve()
    except OSError:
        skip = channel_dir
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        try:
            if folder.resolve() == skip:
                continue
        except OSError:
            if folder == channel_dir:
                continue
        for path in folder.glob("*.md"):
            if not path.is_file() or _DIGEST_FILE.match(path.name):
                continue
            if video_id_from_summary_file(path) == video_id:
                return path
    return None


# ------------------------------ transcript path ----------------------------- #

_VTT_TIMESTAMP = re.compile(
    r"^\d{2}:\d{2}(?::\d{2})?[\.,]\d{3}\s+-->\s+\d{2}:\d{2}(?::\d{2})?[\.,]\d{3}"
)


def caption_cues_from_segments(segments) -> list[dict]:
    """Keep start/duration when the caption API provides them."""
    cues: list[dict] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        piece = str(seg.get("text") or "").strip()
        if not piece:
            continue
        cue: dict = {"text": piece}
        try:
            if seg.get("start") is not None:
                cue["start"] = float(seg.get("start"))
            if seg.get("duration") is not None:
                cue["duration"] = float(seg.get("duration"))
        except (TypeError, ValueError):
            pass
        cues.append(cue)
    return cues


def caption_text_from_segments(segments) -> str | None:
    """Join caption cue dicts (`text` key) into one whitespace-normalized string."""
    parts = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        piece = str(seg.get("text") or "").strip()
        if piece:
            parts.append(piece)
    text = re.sub(r"\s+", " ", " ".join(parts)).strip()
    return text or None


def _vtt_seconds(stamp: str) -> float:
    raw = stamp.replace(",", ".")
    parts = raw.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def parse_vtt_cues(text: str) -> list[dict]:
    """WebVTT cues with start/duration when timestamps are present."""
    cues: list[dict] = []
    start = end = None
    buf: list[str] = []

    def flush() -> None:
        nonlocal start, end, buf
        if start is None:
            return
        piece = re.sub(r"<[^>]+>", "", " ".join(buf)).strip()
        if piece:
            dur = max(0.0, (end or start) - start)
            cues.append({"text": piece, "start": start, "duration": dur})
        start = end = None
        buf = []

    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            flush()
            continue
        upper = line.upper()
        if upper.startswith("WEBVTT") or upper.startswith("NOTE") or upper.startswith("STYLE"):
            continue
        if upper.startswith("KIND:") or upper.startswith("LANGUAGE:"):
            continue
        m = _VTT_TIMESTAMP.match(line)
        if m:
            flush()
            tm = re.match(
                r"^(\d{2}:\d{2}(?::\d{2})?[\.,]\d{3})\s+-->\s+(\d{2}:\d{2}(?::\d{2})?[\.,]\d{3})",
                line,
            )
            if tm:
                start = _vtt_seconds(tm.group(1))
                end = _vtt_seconds(tm.group(2))
            buf = []
            continue
        if re.fullmatch(r"\d+", line):
            continue
        if start is not None:
            buf.append(re.sub(r"<[^>]+>", "", line).strip())
    flush()
    return cues


def parse_vtt(text: str) -> str | None:
    """Turn a WebVTT file into plain transcript text (YouTube auto-captions)."""
    lines: list[str] = []
    prev = ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("WEBVTT") or upper.startswith("NOTE") or upper.startswith("STYLE"):
            continue
        if upper.startswith("KIND:") or upper.startswith("LANGUAGE:"):
            continue
        if _VTT_TIMESTAMP.match(line):
            continue
        if re.fullmatch(r"\d+", line):
            continue
        line = re.sub(r"<[^>]+>", "", line).strip()
        if not line or line == prev:
            continue
        lines.append(line)
        prev = line
    joined = re.sub(r"\s+", " ", " ".join(lines)).strip()
    return joined or None


_RATE_LIMIT_EXC_NAMES = frozenset({"IpBlocked", "RequestBlocked", "TooManyRequests"})
_YTDLP_RATE_LIMIT_RE = re.compile(
    r"\b429\b|too many requests|ipblocked|ip.?blocked|rate.?limit",
    re.I,
)


def _is_caption_rate_limit(exc: BaseException) -> bool:
    """True for YouTube timedtext 429 / IpBlocked — not for missing or disabled tracks."""
    name = type(exc).__name__
    if name in _RATE_LIMIT_EXC_NAMES:
        return True
    blob = f"{name} {exc}".lower()
    if "no transcript" in blob or "transcripts disabled" in blob:
        return False
    return bool(_YTDLP_RATE_LIMIT_RE.search(blob))


def _is_ytdlp_rate_limit(text: str) -> bool:
    return bool(_YTDLP_RATE_LIMIT_RE.search(text or ""))


def _retry_after_from_exc(exc: BaseException) -> float | None:
    """Honor Retry-After when the exception chain still has an HTTP response."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        response = getattr(cur, "response", None)
        headers = getattr(response, "headers", None) if response is not None else None
        if headers is not None:
            raw = headers.get("Retry-After") or headers.get("retry-after")
            if raw:
                try:
                    return max(1.0, float(str(raw).strip()))
                except ValueError:
                    pass
        cur = cur.__cause__ or cur.__context__
    return None


def _caption_backoff_seconds(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff for timedtext 429s: ~15s to 2 min, plus jitter."""
    if retry_after is not None and retry_after > 0:
        base = min(CAPTION_BACKOFF_MAX, max(CAPTION_BACKOFF_MIN, retry_after))
    else:
        base = min(CAPTION_BACKOFF_MAX, CAPTION_BACKOFF_MIN * (2 ** attempt))
    jitter = random.uniform(0.0, 1.0 + base * 0.25)
    return min(CAPTION_BACKOFF_MAX, base + jitter)


def _sleep_caption_backoff(video_id: str, attempt: int, exc: BaseException) -> None:
    kind = type(exc).__name__
    wait = _caption_backoff_seconds(attempt, _retry_after_from_exc(exc))
    total = CAPTION_MAX_RETRIES + 1
    log(
        f"YouTube captions rate-limited ({kind}) for {video_id}; "
        f"retry {attempt + 1}/{total} in {wait:.1f}s"
    )
    time.sleep(wait)


def get_captions_ytdlp(video_id: str, lang: str) -> tuple[str | None, bool]:
    """Download subtitles with yt-dlp (`--skip-download`) and parse VTT.

    Returns (text, rate_limited). text is None when no usable .vtt was written.
    """
    langs = f"{lang}.*,{lang},en.*,en,-live_chat" if lang != "en" else "en.*,en,-live_chat"
    workdir = Path(tempfile.mkdtemp(prefix="ytsub_"))
    try:
        proc = _run_yt_dlp([
            "--skip-download",
            "--write-auto-subs",
            "--write-subs",
            "--sub-langs", langs,
            "--sub-format", "vtt",
            "--no-playlist",
            "--no-warnings",
            "-o", str(workdir / "%(id)s.%(ext)s"),
            f"https://www.youtube.com/watch?v={video_id}",
        ])
        err = (proc.stderr or proc.stdout or "").strip()
        if proc.returncode != 0:
            rate_limited = _is_ytdlp_rate_limit(err)
            snippet = err[-300:]
            if rate_limited:
                log(f"yt-dlp subtitles rate-limited for {video_id}: {snippet}")
            elif snippet:
                log(f"yt-dlp subtitles failed for {video_id}: {snippet}")
            return None, rate_limited
        vtts = sorted(workdir.glob("*.vtt"))
        if not vtts:
            return None, _is_ytdlp_rate_limit(err)
        preferred = []
        rest = []
        lang_l = lang.lower()
        for path in vtts:
            name = path.name.lower()
            if f".{lang_l}." in name or name.endswith(f".{lang_l}.vtt"):
                preferred.append(path)
            elif ".en" in name:
                preferred.append(path)
            else:
                rest.append(path)
        for path in preferred + rest:
            raw_vtt = path.read_text(encoding="utf-8", errors="replace")
            cues = parse_vtt_cues(raw_vtt)
            text = parse_vtt(raw_vtt)
            if text:
                text = filter_transcript(text, video_id=video_id, cues=cues or None)
                return text, False
        return None, False
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def get_captions_ytdlp_with_retry(video_id: str, lang: str) -> tuple[str | None, bool]:
    """yt-dlp subtitles with a couple of 429 backoffs (after transcript-api retries)."""
    last_rl = False
    tries = min(3, CAPTION_MAX_RETRIES + 1)
    for attempt in range(tries):
        text, rate_limited = get_captions_ytdlp(video_id, lang)
        if text:
            return text, False
        if not rate_limited:
            return None, False
        last_rl = True
        if attempt >= tries - 1:
            break
        wait = _caption_backoff_seconds(attempt)
        log(
            f"yt-dlp subtitles still rate-limited for {video_id}; "
            f"retry {attempt + 1}/{tries} in {wait:.1f}s"
        )
        time.sleep(wait)
    return None, last_rl


def _ytt_fetch_once(video_id: str, lang: str) -> str | None:
    """One youtube-transcript-api attempt. None = no captions. Raises on IP block."""
    from youtube_transcript_api import YouTubeTranscriptApi
    from youtube_transcript_api import (
        CouldNotRetrieveTranscript,
        NoTranscriptFound,
        TranscriptsDisabled,
        VideoUnavailable,
    )

    api = YouTubeTranscriptApi()
    langs = [lang, "en"] if lang != "en" else ["en"]

    try:
        fetched = api.fetch(video_id, languages=langs)
    except NoTranscriptFound:
        try:
            tlist = api.list(video_id)
            transcript = next(iter(tlist), None)
            if transcript is None:
                return None
            code = getattr(transcript, "language_code", "?")
            log(f"No {'/'.join(langs)} captions; using '{code}' track instead.")
            fetched = transcript.fetch()
        except NoTranscriptFound:
            return None
        except (TranscriptsDisabled, VideoUnavailable):
            return None
        except CouldNotRetrieveTranscript:
            raise
    except (TranscriptsDisabled, VideoUnavailable):
        return None
    except CouldNotRetrieveTranscript:
        raise

    raw = fetched.to_raw_data() if hasattr(fetched, "to_raw_data") else fetched
    cues = caption_cues_from_segments(raw)
    text = caption_text_from_segments(raw)
    if text:
        text = filter_transcript(text, video_id=video_id, cues=cues or None)
    return text


def get_captions(video_id: str, lang: str) -> tuple[str | None, str]:
    """Return (transcript, source) from captions.

    source is 'transcript-api' or 'yt-dlp'. (None, '') means truly no usable track.
    HTTP 429 / IpBlocked is retried, then yt-dlp .vtt; if still blocked, raises
    CaptionRateLimitError — never treated as "this video has no captions".
    """
    rate_limited = False
    last_kind = ""
    attempts = CAPTION_MAX_RETRIES + 1
    for attempt in range(attempts):
        try:
            text = _ytt_fetch_once(video_id, lang)
            if text:
                log(f"Captions via youtube-transcript-api for {video_id}.")
                return text, "transcript-api"
            break
        except Exception as e:
            if _is_caption_rate_limit(e):
                rate_limited = True
                last_kind = type(e).__name__
                if attempt >= CAPTION_MAX_RETRIES:
                    log(
                        f"YouTube timedtext still rate-limited for {video_id} after "
                        f"{attempts} attempts ({last_kind}). Trying yt-dlp subtitles."
                    )
                    break
                _sleep_caption_backoff(video_id, attempt, e)
                continue
            from youtube_transcript_api import CouldNotRetrieveTranscript

            if isinstance(e, CouldNotRetrieveTranscript):
                log(
                    f"Caption API {type(e).__name__} for {video_id} (not a rate-limit); "
                    "trying yt-dlp subtitles."
                )
                break
            raise

    text, ytdlp_rl = get_captions_ytdlp_with_retry(video_id, lang)
    if text:
        log(f"Captions via yt-dlp subtitles for {video_id}.")
        return text, "yt-dlp"
    if rate_limited or ytdlp_rl:
        kind = last_kind or "HTTP 429"
        raise CaptionRateLimitError(
            f"YouTube rate-limited captions for {video_id} ({kind}) "
            "after transcript-api retries and yt-dlp subtitles."
        )
    return None, ""


def fetch_transcript(
    video_id: str,
    lang: str,
    *,
    keep_audio: bool = False,
    allow_whisper: bool = True,
) -> tuple[str, str]:
    """Captions first; Whisper only after 429s or truly missing tracks.

    Fallback order: transcript-api → wait/retry → yt-dlp subs → local Whisper
    (then Groq, then OpenRouter STT). When allow_whisper is False, missing captions
    return ("", "whisper-needed") and a 429 with no STT provider still raises.
    """
    try:
        text, source = get_captions(video_id, lang)
    except CaptionRateLimitError:
        log(f"YouTube rate-limited captions for {video_id} (not a missing transcript).")
        if allow_whisper and stt_available():
            log(f"Queueing Whisper fallback for {video_id}.")
            raw = whisper_fallback(video_id, keep_audio=keep_audio)
            return filter_transcript(raw, video_id=video_id, cues=None), "whisper"
        raise RateLimitError(
            f"YouTube rate-limited captions for {video_id}; no Whisper provider is "
            "configured (local WHISPER_CLI/WHISPER_PYTHON, GROQ_API_KEY, or "
            "OPENROUTER_API_KEY), so audio transcription can't run. Wait before "
            "rerunning the batch — do not hammer timedtext."
        )
    if text:
        return text, source
    log(f"No captions/transcript for {video_id} (tracks missing or disabled).")
    if not allow_whisper:
        return "", "whisper-needed"
    raw = whisper_fallback(video_id, keep_audio=keep_audio)
    return filter_transcript(raw, video_id=video_id, cues=None), "whisper"


def acquire_transcript(
    video_id: str,
    lang: str,
) -> tuple[str, str, bool]:
    """Captions/VTT only. Returns (text, source, needs_whisper). Never uses GPU."""
    try:
        text, source = get_captions(video_id, lang)
    except CaptionRateLimitError:
        log(f"YouTube rate-limited captions for {video_id} (not a missing transcript).")
        if stt_available():
            return "", "whisper-needed", True
        raise RateLimitError(
            f"YouTube rate-limited captions for {video_id}; no Whisper provider is "
            "configured (local WHISPER_CLI/WHISPER_PYTHON, GROQ_API_KEY, or "
            "OPENROUTER_API_KEY), so audio transcription can't run. Wait before "
            "rerunning the batch — do not hammer timedtext."
        )
    if text:
        return text, source, False
    log(f"No captions/transcript for {video_id} (tracks missing or disabled).")
    return "", "whisper-needed", True


def stt_available() -> bool:
    """True if any Whisper/STT provider can run (local, Groq, or OpenRouter)."""
    return bool(whisper_provider_names())


def whisper_provider_names() -> list[str]:
    """Configured STT providers in order: local → Groq → OpenRouter."""
    names: list[str] = []
    if whisper_local.local_whisper_available():
        names.append("local")
    if GROQ_API_KEY:
        names.append("groq")
    if OPENROUTER_API_KEY:
        names.append("openrouter")
    return names

def download_audio(video_id: str, workdir: Path) -> Path:
    """Download bestaudio as a compact mono 16kHz mp3 via yt-dlp (+ffmpeg)."""
    out_tmpl = str(workdir / "audio.%(ext)s")
    log("Downloading audio with yt-dlp ...")
    proc = _run_yt_dlp([
        "-f", "bestaudio",
        "-x", "--audio-format", "mp3",
        "--postprocessor-args", "ffmpeg:-ac 1 -ar 16000 -b:a 48k",
        "--no-playlist",
        "-o", out_tmpl,
        f"https://www.youtube.com/watch?v={video_id}",
    ])
    if proc.returncode != 0:
        err = proc.stderr[-600:] if proc.stderr else ""
        if _is_ytdlp_rate_limit(err):
            raise RateLimitError(
                f"YouTube rate-limited audio download for {video_id} (not missing captions)."
            )
        raise SummarizerError(f"yt-dlp failed:\n{err}")
    mp3 = workdir / "audio.mp3"
    if not mp3.exists():
        candidates = list(workdir.glob("audio.*"))
        if not candidates:
            raise SummarizerError("Audio download produced no file.")
        mp3 = candidates[0]
    return mp3


def segment_audio(audio: Path, workdir: Path) -> list[Path]:
    """Split audio into fixed-length segments so each stays under Groq's limit."""
    pattern = str(workdir / "seg_%03d.mp3")
    cmd = [
        "ffmpeg", "-y", "-i", str(audio),
        "-f", "segment", "-segment_time", str(AUDIO_SEGMENT_SECONDS),
        "-c", "copy", pattern,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SummarizerError(f"ffmpeg segmenting failed:\n{proc.stderr[-600:]}")
    segments = sorted(workdir.glob("seg_*.mp3"))
    return segments or [audio]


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


def groq_transcribe(path: Path) -> str:
    last_detail = ""
    for attempt in range(MAX_RETRIES + 1):
        try:
            with open(path, "rb") as f:
                r = requests.post(
                    GROQ_URL,
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                    files={"file": (path.name, f, "audio/mpeg")},
                    data={"model": GROQ_WHISPER_MODEL, "response_format": "text", "temperature": "0"},
                    timeout=600,
                )
        except requests.RequestException as e:
            last_detail = type(e).__name__
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("Groq", attempt)
            continue
        if _is_rate_limited(r):
            last_detail = f"HTTP {r.status_code}"
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("Groq", attempt, r)
            continue
        if not r.ok:
            raise SummarizerError(f"Groq transcription failed ({r.status_code}): {r.text[:300]}")
        return r.text.strip()
    raise RateLimitError(f"Groq transcription still rate-limited after {MAX_RETRIES + 1} attempts ({last_detail})")


def _openrouter_transcribe_text(data: object) -> str:
    if isinstance(data, str):
        return data.strip()
    if not isinstance(data, dict):
        return ""
    text = data.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    # Some providers nest the transcript.
    inner = data.get("output") or data.get("result")
    if isinstance(inner, dict) and isinstance(inner.get("text"), str):
        return inner["text"].strip()
    if isinstance(inner, str):
        return inner.strip()
    return ""


def _audio_format_for_stt(path: Path) -> str:
    ext = path.suffix.lower().lstrip(".")
    if ext in ("mp3", "mp4", "mpeg", "mpga", "m4a", "wav", "webm", "ogg", "flac", "aac"):
        return "mp3" if ext in ("mpeg", "mpga") else ext
    return "mp3"


def openrouter_stt_payload(path: Path) -> dict:
    """JSON body for OpenRouter /audio/transcriptions (base64 input_audio)."""
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return {
        "model": OPENROUTER_TRANSCRIBE_MODEL,
        "input_audio": {"data": b64, "format": _audio_format_for_stt(path)},
    }


def openrouter_transcribe(path: Path) -> str:
    if not OPENROUTER_API_KEY:
        raise SummarizerError("OPENROUTER_API_KEY isn't set. Add it to .env.")
    last_detail = ""
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "X-Title": "yt-summarize",
    }
    payload = openrouter_stt_payload(path)
    for attempt in range(MAX_RETRIES + 1):
        try:
            r = requests.post(
                OPENROUTER_TRANSCRIBE_URL,
                headers=headers,
                json=payload,
                timeout=600,
            )
        except requests.RequestException as e:
            last_detail = type(e).__name__
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("OpenRouter STT", attempt)
            continue
        if _is_rate_limited(r):
            last_detail = f"HTTP {r.status_code}"
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("OpenRouter STT", attempt, r)
            continue
        if not r.ok:
            raise SummarizerError(
                f"OpenRouter transcription failed ({r.status_code}): {r.text[:300]}"
            )
        try:
            data = r.json()
        except ValueError:
            return (r.text or "").strip()
        if isinstance(data, dict) and data.get("error"):
            err = data["error"]
            raise SummarizerError(f"OpenRouter transcription error: {err}")
        text = _openrouter_transcribe_text(data)
        if text:
            return text
        last_detail = "empty transcript"
        break
    if last_detail == "empty transcript":
        raise SummarizerError("OpenRouter transcription returned no text.")
    raise RateLimitError(
        f"OpenRouter transcription still rate-limited after {MAX_RETRIES + 1} attempts ({last_detail})"
    )


def whisper_fallback(video_id: str, keep_audio: bool = False) -> str:
    """Local Whisper first, then Groq, then OpenRouter STT. Local uses the full mp3."""
    providers = whisper_provider_names()
    if not providers:
        raise SummarizerError(
            "This video has no captions/transcript and no Whisper provider is configured "
            "(local WHISPER_CLI/WHISPER_PYTHON, GROQ_API_KEY, or OPENROUTER_API_KEY), "
            "so audio transcription can't run."
        )
    if not shutil.which("ffmpeg"):
        raise SummarizerError(
            "ffmpeg wasn't found on PATH - the Whisper fallback needs it.\n"
            "  Windows:  winget install Gyan.FFmpeg   (then open a new terminal)\n"
            "  macOS:    brew install ffmpeg"
        )
    workdir = Path(tempfile.mkdtemp(prefix="ytsum_"))
    errors: list[str] = []
    try:
        audio = download_audio(video_id, workdir)
        if "local" in providers:
            log(f"Transcribing {audio.name} via local faster-whisper ...")
            try:
                text = whisper_local.transcribe_file(audio)
                text = re.sub(r"\s+", " ", text).strip()
                if text:
                    return text
                errors.append("local Whisper returned no text")
            except whisper_local.WhisperLocalError as e:
                errors.append(str(e))
                log(f"Local Whisper failed; trying next STT provider if any ({e})")
        cloud = [p for p in providers if p != "local"]
        if not cloud:
            raise SummarizerError(
                "Whisper returned no text. " + ("; ".join(errors) if errors else "")
            )
        segments = segment_audio(audio, workdir)
        for name in cloud:
            if name == "groq":
                transcribe = groq_transcribe
                label = f"Groq ({GROQ_WHISPER_MODEL})"
            else:
                transcribe = openrouter_transcribe
                label = f"OpenRouter STT ({OPENROUTER_TRANSCRIBE_MODEL})"
            log(f"Transcribing {len(segments)} segment(s) via {label} ...")
            try:
                parts = []
                for idx, seg in enumerate(segments, 1):
                    log(f"  segment {idx}/{len(segments)}")
                    parts.append(transcribe(seg))
                text = re.sub(r"\s+", " ", " ".join(parts)).strip()
                if text:
                    return text
                errors.append(f"{label} returned no text")
            except (SummarizerError, RateLimitError) as e:
                errors.append(str(e))
                log(f"{label} failed; trying next STT provider if any")
                continue
        raise SummarizerError(
            "Whisper returned no text. " + ("; ".join(errors) if errors else "")
        )
    finally:
        if keep_audio:
            log(f"Audio kept at: {workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


def unload_whisper() -> None:
    """Call after Phase 2 so Ollama can use the GPU. Whisper already ran in subprocesses."""
    whisper_local.unload()
    log("Whisper unloaded; GPU is free for Ollama.")


# ------------------------------ summarization ------------------------------- #

_SENTENCE_END = frozenset(".?!")


def _word_ends_sentence(word: str) -> bool:
    return bool(word) and word[-1] in _SENTENCE_END


def _units_from_cues(cues: list[dict]) -> list[list[str]] | None:
    """Group cue texts on timestamp gaps above TIMESTAMP_GAP_SECONDS."""
    groups: list[list[str]] = []
    current: list[str] = []
    prev_end: float | None = None
    used_ts = False
    for cue in cues:
        text = str(cue.get("text") or "").strip()
        if not text:
            continue
        try:
            start = float(cue["start"]) if cue.get("start") is not None else None
            dur = float(cue.get("duration") or 0.0)
        except (TypeError, ValueError, KeyError):
            start = None
            dur = 0.0
        if start is not None:
            used_ts = True
            if prev_end is not None and start - prev_end > TIMESTAMP_GAP_SECONDS and current:
                groups.append(current)
                current = []
            prev_end = start + dur
        current.extend(text.split())
    if current:
        groups.append(current)
    if not used_ts or not groups:
        return None
    return groups


def _units_from_sentences(text: str) -> list[list[str]]:
    words = (text or "").split()
    if not words:
        return []
    units: list[list[str]] = []
    buf: list[str] = []
    for w in words:
        buf.append(w)
        if _word_ends_sentence(w):
            units.append(buf)
            buf = []
    if buf:
        units.append(buf)
    return units


def split_transcript_chunks(
    text: str,
    limit: int,
    *,
    overlap: int | None = None,
    min_tail_ratio: float | None = None,
    cues: list[dict] | None = None,
) -> list[str]:
    """Sentence or timestamp-gap units, packed to `limit`, with overlap and tail merge.

    Overlap scales with `limit` so small unit-test limits stay non-overlapping
    (1800 → 150; a limit of 8 → 0).
    """
    words = (text or "").split()
    if not words:
        return []
    limit = max(1, int(limit))
    if overlap is None:
        overlap = int(limit * CHUNK_OVERLAP_WORDS / max(CHUNK_TARGET_WORDS, 1))
    overlap = max(0, int(overlap))
    if min_tail_ratio is None:
        min_tail_ratio = CHUNK_MIN_TAIL_RATIO

    units = _units_from_cues(cues) if cues else None
    if units is None:
        units = _units_from_sentences(text)

    packed: list[list[str]] = []
    current: list[str] = []

    def _flush() -> None:
        nonlocal current
        if current:
            packed.append(current)
            current = current[-overlap:] if overlap else []

    for unit in units:
        if len(unit) > limit:
            _flush()
            for i in range(0, len(unit), limit):
                piece = unit[i : i + limit]
                if current and len(current) + len(piece) > limit:
                    packed.append(current)
                    current = (current[-overlap:] if overlap else []) + piece
                else:
                    current = current + piece
            continue
        if current and len(current) + len(unit) > limit:
            packed.append(current)
            current = (current[-overlap:] if overlap else []) + unit
        else:
            current = current + unit
    if current:
        packed.append(current)

    if len(packed) >= 2 and len(packed[-1]) < min_tail_ratio * limit:
        packed[-2] = packed[-2] + packed[-1]
        packed.pop()

    return [" ".join(c) for c in packed if c]


def _label_chunk_blocks(partials: list[str]) -> str:
    n = len(partials)
    return "\n\n".join(
        f"--- Chunk {i} of {n} ---\n{part}" for i, part in enumerate(partials, 1)
    )


def _reduce_partials(
    partials: list[str],
    title: str,
    author: str,
    model: str,
    n_bullets: int,
    *,
    transcript: str,
    chunk_target: int,
    level: int,
    remapped: bool,
) -> str:
    combined = _label_chunk_blocks(partials)
    limit = effective_max_words_single_pass()
    if len(combined.split()) <= limit or level >= 2:
        if len(combined.split()) > limit and level >= 2 and not remapped:
            bumped = max(chunk_target + 400, int(chunk_target * 1.4))
            log(f"Reduce still over {limit} words after 2 levels; re-mapping at {bumped} words/chunk.")
            return _map_reduce(
                transcript,
                title,
                author,
                model,
                n_bullets,
                chunk_target=bumped,
                remapped=True,
            )
        return chat(
            FINAL_SYSTEM,
            reduce_user(
                title,
                author,
                n_bullets,
                combined,
                transcript_words=len((transcript or "").split()),
            ),
            model,
            max_tokens=SUMMARY_MAX_TOKENS,
        )

    batches: list[list[str]] = []
    current: list[str] = []
    current_words = 0
    for part in partials:
        n = len(part.split())
        if current and current_words + n > limit:
            batches.append(current)
            current = []
            current_words = 0
        current.append(part)
        current_words += n
    if current:
        batches.append(current)

    mids: list[str] = []
    for batch in batches:
        if len(batch) == 1 and len(batch[0].split()) <= limit:
            mids.append(batch[0])
            continue
        mids.append(
            _reduce_partials(
                batch,
                title,
                author,
                model,
                n_bullets,
                transcript=transcript,
                chunk_target=chunk_target,
                level=level + 1,
                remapped=remapped,
            )
        )
    return _reduce_partials(
        mids,
        title,
        author,
        model,
        n_bullets,
        transcript=transcript,
        chunk_target=chunk_target,
        level=level + 1,
        remapped=remapped,
    )


def _map_reduce(
    transcript: str,
    title: str,
    author: str,
    model: str,
    n_bullets: int,
    *,
    chunk_target: int,
    remapped: bool = False,
    cues: list[dict] | None = None,
) -> str:
    chunks = split_transcript_chunks(transcript, chunk_target, cues=cues)
    if not chunks:
        chunks = [transcript]
    log(f"Long transcript - map-reduce over {len(chunks)} chunks (target {chunk_target}).")
    n = len(chunks)
    partials = []
    for i, chunk in enumerate(chunks, 1):
        partials.append(
            chat(
                CHUNK_SYSTEM,
                f"Part {i} of {n}. Write between {CHUNK_BULLETS_MIN} and {CHUNK_BULLETS_MAX} bullets.\n"
                f"\nTranscript part:\n{chunk}",
                model,
            )
        )
    return _reduce_partials(
        partials,
        title,
        author,
        model,
        n_bullets,
        transcript=transcript,
        chunk_target=chunk_target,
        level=0,
        remapped=remapped,
    )


def summarize(
    transcript: str,
    title: str,
    author: str,
    model: str,
    *,
    cues: list[dict] | None = None,
) -> str:
    words = transcript.split()
    limit = effective_max_words_single_pass()
    n_bullets = bullet_target(len(words), reduce=len(words) > limit)

    if len(words) <= limit:
        user = single_pass_user(title, author, n_bullets, transcript)
        return chat(
            FINAL_SYSTEM,
            user,
            model,
            max_tokens=SUMMARY_MAX_TOKENS,
        )

    return _map_reduce(
        transcript,
        title,
        author,
        model,
        n_bullets,
        chunk_target=CHUNK_TARGET_WORDS,
        cues=cues,
    )


# --------------------------------- delivery --------------------------------- #

def split_for_telegram(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for line in text.split("\n"):
        piece = line + "\n"
        if len(current) + len(piece) > limit:
            if current:
                chunks.append(current.rstrip())
                current = ""
            while len(piece) > limit:  # a single very long line
                chunks.append(piece[:limit])
                piece = piece[limit:]
        current += piece
    if current.strip():
        chunks.append(current.rstrip())
    return chunks


def normalize_telegram_phone(phone: str) -> str:
    """Normalize to +E.164 digits (keep leading +). Empty input → empty string."""
    raw = (phone or "").strip()
    if not raw:
        return ""
    digits = re.sub(r"\D+", "", raw)
    if not digits:
        return ""
    return "+" + digits


def telegram_delivery_configured() -> bool:
    return bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)


def telegram_not_configured_hint() -> str:
    phone = normalize_telegram_phone(TELEGRAM_RECIPIENT_PHONE) or TELEGRAM_RECIPIENT_PHONE or "(unset)"
    return (
        "Telegram is not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env. "
        f"Intended recipient: {phone}. "
        "Bots cannot dial a phone number. Ask that person (you do not need their phone) to open "
        "the bot once and send any message, then run: python yt_summarize.py --resolve-telegram-chat"
    )


def list_telegram_chats_from_updates() -> list[dict[str, str]]:
    """Return recent chats that messaged the bot (from getUpdates)."""
    if not TELEGRAM_BOT_TOKEN:
        raise SummarizerError("TELEGRAM_BOT_TOKEN is not set")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    try:
        r = requests.get(url, timeout=30)
    except requests.RequestException as e:
        raise SummarizerError(f"Telegram getUpdates failed: {type(e).__name__}") from e
    if not r.ok:
        raise SummarizerError(f"Telegram getUpdates failed ({r.status_code}): {r.text[:200]}")
    try:
        payload = r.json()
    except ValueError as e:
        raise SummarizerError("Telegram getUpdates returned non-JSON") from e
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise SummarizerError(f"Telegram getUpdates failed: {r.text[:200]}")
    seen: dict[str, dict[str, str]] = {}
    for upd in payload.get("result") or []:
        if not isinstance(upd, dict):
            continue
        msg = upd.get("message") or upd.get("edited_message") or {}
        if not isinstance(msg, dict):
            continue
        chat = msg.get("chat") or {}
        if not isinstance(chat, dict):
            continue
        if chat.get("type") not in {"private", "group", "supergroup", "channel"}:
            continue
        chat_id = chat.get("id")
        if chat_id is None:
            continue
        key = str(chat_id)
        user = msg.get("from") or {}
        username = ""
        if isinstance(user, dict):
            username = str(user.get("username") or "").strip()
        name_parts = [
            str(chat.get("first_name") or "").strip(),
            str(chat.get("last_name") or "").strip(),
            str(chat.get("title") or "").strip(),
        ]
        display = " ".join(p for p in name_parts if p).strip() or username or key
        seen[key] = {
            "chat_id": key,
            "type": str(chat.get("type") or ""),
            "name": display,
            "username": username,
        }
    return list(seen.values())


def resolve_telegram_chat(*, print_env_line: bool = True) -> int:
    """Print chat ids from getUpdates so TELEGRAM_CHAT_ID can be set for the recipient."""
    phone = normalize_telegram_phone(TELEGRAM_RECIPIENT_PHONE) or TELEGRAM_RECIPIENT_PHONE
    safe_print(
        "You do not need access to the recipient's phone.\n"
        "Telegram bots cannot send to a phone number — the recipient (or a shared group) "
        "must contact the bot once so a chat_id exists.\n"
        f"\nFor DM to {phone or '(set TELEGRAM_RECIPIENT_PHONE)'}:\n"
        "1. Send them your bot link: https://t.me/<YourBotUsername> (from @BotFather).\n"
        "2. They open it and send any message (e.g. hello). ~10 seconds, one-time.\n"
        "3. Re-run this command; copy their chat_id into .env as TELEGRAM_CHAT_ID.\n"
        "\nOr use a private group: create it, add your sister + the bot, post once in the group,\n"
        "then use the group's (usually negative) chat_id.\n"
    )
    chats = list_telegram_chats_from_updates()
    if not chats:
        safe_print(
            "No chats found yet. After they message the bot (or you post in the shared group), "
            "re-run --resolve-telegram-chat."
        )
        return 1
    for c in chats:
        uname = f" @{c['username']}" if c.get("username") else ""
        safe_print(f"  chat_id={c['chat_id']}  type={c['type']}  name={c['name']}{uname}")
    if print_env_line and len(chats) == 1:
        safe_print(f"\nSuggested .env line:\nTELEGRAM_CHAT_ID={chats[0]['chat_id']}")
    elif print_env_line:
        safe_print(
            "\nPick her private chat (or the shared group) and set TELEGRAM_CHAT_ID=<that id> in .env"
        )
    return 0


def send_telegram(text: str) -> bool:
    """Send to Telegram as plain text (no parse_mode, so odd characters can't break it)."""
    if not telegram_delivery_configured():
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for chunk in split_for_telegram(text):
        r = requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "disable_web_page_preview": True},
            timeout=30,
        )
        if not r.ok:
            raise SummarizerError(f"Telegram send failed ({r.status_code}): {r.text[:200]}")
    return True


def _document_mime(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".pdf":
        return "application/pdf"
    if suf == ".docx":
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if suf == ".pptx":
        return "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    if suf == ".md":
        return "text/markdown"
    if suf == ".txt":
        return "text/plain"
    return "application/octet-stream"


def send_telegram_document(path: Path, caption: str) -> bool:
    """Send a file via Bot API sendDocument. Caption is truncated to 1024 chars."""
    if not telegram_delivery_configured():
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    cap = (caption or "")[:TELEGRAM_CAPTION_LIMIT]
    mime = _document_mime(path)
    last_detail = ""
    for attempt in range(MAX_RETRIES + 1):
        try:
            with open(path, "rb") as f:
                r = requests.post(
                    url,
                    data={"chat_id": TELEGRAM_CHAT_ID, "caption": cap},
                    files={
                        "document": (
                            path.name,
                            f,
                            mime,
                        )
                    },
                    timeout=120,
                )
        except requests.RequestException as e:
            last_detail = type(e).__name__
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("Telegram", attempt)
            continue
        if _is_rate_limited(r):
            last_detail = f"HTTP {r.status_code}"
            if attempt >= MAX_RETRIES:
                break
            _sleep_backoff("Telegram", attempt, r)
            continue
        if not r.ok:
            raise SummarizerError(
                f"Telegram sendDocument failed ({r.status_code}): {r.text[:200]}"
            )
        try:
            data = r.json()
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("ok") is False:
            raise SummarizerError(f"Telegram sendDocument failed: {r.text[:200]}")
        return True
    raise RateLimitError(
        f"Telegram sendDocument still rate-limited after {MAX_RETRIES + 1} attempts ({last_detail})"
    )


def save_local(
    text: str,
    title: str,
    save_dir: Path,
    video_id: str,
    upload_dt: datetime | None = None,
) -> Path:
    directory = Path(save_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / summary_filename(title, video_id, upload_dt)
    path.write_text(text, encoding="utf-8")
    return path


# ------------------------------- daily digest ------------------------------- #

def digest_today_stamps(when: datetime | None = None) -> tuple[str, str]:
    dt = as_ist(when or datetime.now(timezone.utc))
    return dt.strftime("%Y%m%d"), dt.strftime("%Y-%m-%d")


def digest_stamps_for(content_day: date) -> tuple[str, str]:
    return content_day.strftime("%Y%m%d"), content_day.strftime("%Y-%m-%d")


def content_date_from_args(args: argparse.Namespace) -> date | None:
    raw = getattr(args, "date", None)
    if raw:
        return parse_iso_date(str(raw))
    if getattr(args, "ist_yesterday", False):
        return ist_yesterday_window()[2]
    return None


def content_window_from_args(args: argparse.Namespace) -> tuple[datetime, datetime] | None:
    existing = getattr(args, "content_window", None)
    if existing:
        return existing
    content_day = content_date_from_args(args)
    if content_day is None:
        return None
    return ist_content_window(content_day, getattr(args, "days", None))


def _digest_channel_dirs(save_root: Path, channel_urls: list[str] | None) -> list[Path]:
    if not save_root.is_dir():
        return []
    subdirs = [p for p in sorted(save_root.iterdir()) if p.is_dir()]
    if not channel_urls:
        return subdirs
    wanted_names: set[str] = set()
    playlist_dirs: list[Path] = []
    for url in channel_urls:
        pid = playlist_id(url)
        if pid:
            # The folder is named after the playlist title, so resolve it via the
            # marker file rather than the URL (no yt-dlp call in a digest-only run).
            found = find_playlist_folder(save_root, pid)
            if found is not None:
                playlist_dirs.append(found)
            else:
                wanted_names.add(sanitize_folder_name(channel_slug(url)))
            continue
        wanted_names.add(sanitize_folder_name(channel_slug(url)))
    wanted_keys = {norm_key(n) for n in wanted_names}
    matched: list[Path] = []
    seen: set[str] = set()
    for path in subdirs:
        key = str(path)
        if path.name in wanted_names or norm_key(path.name) in wanted_keys:
            matched.append(path)
            seen.add(key)
    for name in wanted_names:
        path = save_root / name
        if path.is_dir() and str(path) not in seen:
            matched.append(path)
            seen.add(str(path))
    for path in playlist_dirs:
        if str(path) not in seen:
            matched.append(path)
            seen.add(str(path))
    xdesk = save_root / X_DESK_NAME
    if xdesk.is_dir() and str(xdesk) not in seen:
        matched.append(xdesk)
        seen.add(str(xdesk))
    return matched


def collect_digest_items(
    save_root: Path,
    days: int,
    channel_urls: list[str] | None,
    *,
    content_day: date | None = None,
    lookback_days: int | None = None,
) -> list[dict]:
    """On-disk per-video summaries in the lookback window.

    With `content_day`, include files whose YYYYMMDD prefix is one of the IST
    calendar days the window covers (`lookback_days`, default 1, ending on the
    content day). Otherwise keep the legacy UTC rolling `--days` window.
    """
    ymds: set[str] = set()
    if content_day is not None:
        covered = ist_content_days(content_day, lookback_days)
        ymds = {d.strftime("%Y%m%d") for d in covered}
        log(
            f"Digest IST content day: {content_day.isoformat()} "
            f"(filename prefixes {', '.join(sorted(ymds))})"
        )
    else:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=days)
        log(
            f"Digest date cutoff: {cutoff.strftime('%Y-%m-%d %H:%M:%S')} UTC "
            f"(now {now.strftime('%Y-%m-%d %H:%M:%S')} UTC, last {days} days)"
        )
    items: list[dict] = []
    for folder in _digest_channel_dirs(save_root, channel_urls):
        # A playlist section is labelled with the playlist folder name; each video's
        # own byline would scatter it across the uploading channels instead.
        folder_label = folder.name if is_playlist_folder(folder) else ""
        for path in sorted(folder.glob("*.md")):
            if not path.is_file() or _DIGEST_FILE.match(path.name):
                continue
            dt = _date_prefix_from_name(path.name)
            if content_day is not None:
                if dt is None or dt.strftime("%Y%m%d") not in ymds:
                    continue
            else:
                now = datetime.now(timezone.utc)
                cutoff = now - timedelta(days=days)
                if dt is None or not _in_window(dt, cutoff, used_timestamp=False):
                    continue
            vid = video_id_from_summary_file(path)
            tweets_file = is_tweets_summary_file(path)
            if not vid and not tweets_file:
                log(f"Digest skip (no video id): {path}")
                continue
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                log(f"Digest skip (unreadable {path}): {e}")
                continue
            body = extract_tldr_key_points(raw, origin=path.name)
            if not body:
                log(f"Digest skip (empty summary body): {path}")
                continue
            if tweets_file:
                items.append({
                    "channel": X_DESK_NAME,
                    "title": X_DESK_NAME,
                    "video_id": "tweets",
                    "url": "",
                    "body": body,
                    "dt": dt,
                    "path": path,
                })
                continue
            items.append({
                "channel": folder_label or author_from_summary_file(path) or folder.name,
                "title": title_from_summary_header(path),
                "video_id": vid,
                "url": f"https://youtu.be/{vid}",
                "body": body,
                "dt": dt,
                "path": path,
            })
    items.sort(key=lambda it: (it["channel"].lower(), it["dt"], it["title"].lower()))
    return items


def format_digest_notes(items: list[dict]) -> str:
    parts = []
    for it in items:
        parts.append(
            f"SOURCE: {it['channel']}\n"
            f"TITLE: {it['title']}\n"
            f"URL: {it['url']}\n"
            f"ID: {it['video_id']}\n\n"
            f"{it['body']}"
        )
    return "\n\n====\n\n".join(parts)


def digest_source_names(items: list[dict]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for it in items:
        name = str(it.get("channel") or "").strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def digest_item_extract(body: str) -> str:
    """TL;DR + bullets + notes from a saved summary. Drops Tags/Entities."""
    blocks = _summary_blocks((body or "").replace("\r\n", "\n").split("\n"))
    parts: list[str] = []
    for kind, lines in blocks:
        if kind in ("tags", "entities"):
            continue
        chunk = "\n".join(lines).strip()
        if chunk:
            parts.append(chunk)
    return "\n\n".join(parts)


def _group_digest_items(items: list[dict]) -> list[tuple[str, list[dict]]]:
    groups: list[tuple[str, list[dict]]] = []
    index: dict[str, int] = {}
    for it in items:
        name = str(it.get("channel") or "").strip() or "Unknown"
        if name not in index:
            index[name] = len(groups)
            groups.append((name, []))
        groups[index[name]][1].append(it)
    return groups


def assemble_digest_sections(items: list[dict]) -> str:
    """One ``## source`` section per channel, body copied from on-disk extracts."""
    sections: list[str] = []
    for name, group in _group_digest_items(items):
        blocks = [f"## {name}"]
        for it in group:
            title = str(it.get("title") or "").strip()
            url = str(it.get("url") or "").strip()
            vid = str(it.get("video_id") or "").strip()
            if title and title != name:
                blocks.append(f"**{title}**")
            if url:
                blocks.append(url)
            elif vid and vid != "tweets":
                blocks.append(f"https://youtu.be/{vid}")
            extract = digest_item_extract(str(it.get("body") or ""))
            if extract:
                blocks.append(extract)
        sections.append("\n\n".join(blocks))
    return "\n\n".join(sections)


_TRUNC_TAIL = re.compile(
    r"(?:"
    r"[,;:]\s*$"
    r"|[\u2013\u2014-]\s*$"
    r"|\b(?:and|or|but|the|a|an|of|to|for|with|in|on|at|as|by|from|that|which)\s*$"
    r")",
    re.I,
)


def digest_text_looks_truncated(text: str) -> bool:
    """True when the last content line is cut mid-clause (e.g. ends with 'and')."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return True
    last = lines[-1]
    if last.startswith("#"):
        return True
    return bool(_TRUNC_TAIL.search(last))


def digest_heading_names(text: str) -> list[str]:
    parsed = _parse_digest_markdown(text or "")
    return [str(c.get("name") or "") for c in parsed.get("channels") or [] if c.get("name")]


def digest_coverage_gaps(text: str, items: list[dict]) -> list[str]:
    """Why a digest is incomplete relative to the on-disk items it was built from."""
    blob = text or ""
    present = set(digest_heading_names(blob))
    gaps: list[str] = []
    for name in digest_source_names(items):
        if name not in present:
            gaps.append(f"missing source heading {name!r}")
    for it in items:
        vid = str(it.get("video_id") or "").strip()
        title = str(it.get("title") or "").strip()
        channel = str(it.get("channel") or "").strip()
        if vid and vid != "tweets" and vid not in blob and title not in blob:
            gaps.append(f"missing video {vid}")
        extract = digest_item_extract(str(it.get("body") or ""))
        probe = ""
        for line in extract.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            tldr_m = _TLDR_LINE.match(stripped)
            if tldr_m:
                probe = (tldr_m.group(1) if tldr_m.lastindex else "").strip()
                if not probe and ":" in stripped:
                    probe = stripped.split(":", 1)[-1].strip()
            elif _BULLET_LINE.match(stripped):
                probe = stripped.lstrip("-*• ").strip()
            else:
                continue
            probe = probe.strip("*").strip()[:80]
            if probe and probe not in blob:
                gaps.append(f"missing extract from {channel or vid or title}")
            break
    return gaps


def assert_digest_complete(text: str, items: list[dict]) -> None:
    """Refuse a digest that dropped a source or was cut mid-sentence by the LLM.

    A tail that matches the last on-disk extract is allowed (the source file
    itself may end mid-sentence). A tail that does not is a synthesis cut.
    """
    if not (text or "").strip():
        raise SummarizerError("digest is empty")
    gaps = digest_coverage_gaps(text, items)
    if gaps:
        raise SummarizerError("digest is incomplete: " + "; ".join(gaps))
    if not digest_text_looks_truncated(text):
        return
    last_extract = digest_item_extract(str((items or [{}])[-1].get("body") or ""))
    src_lines = [ln.strip() for ln in last_extract.splitlines() if ln.strip()]
    out_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if src_lines and out_lines and src_lines[-1] == out_lines[-1]:
        return
    raise SummarizerError("digest output looks truncated (cut mid-sentence)")


def fallback_digest_tldr(items: list[dict]) -> str:
    """Join first sentences of per-item TL;DRs when the LLM TL;DR is unusable."""
    sentences: list[str] = []
    for it in items:
        extract = digest_item_extract(str(it.get("body") or ""))
        for line in extract.splitlines():
            stripped = line.strip()
            m = _TLDR_LINE.match(stripped)
            if not m:
                continue
            rest = (m.group(1) if m.lastindex else "").strip()
            if not rest and ":" in stripped:
                rest = stripped.split(":", 1)[-1].strip()
            rest = rest.strip("*").strip()
            if not rest:
                break
            cut = re.split(r"(?<=[.!?])\s+", rest, maxsplit=1)[0].strip()
            if cut:
                sentences.append(cut)
            break
    return " ".join(sentences) if sentences else "See source sections below."


def _coerce_tldr_text(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        m = _TLDR_LINE.match(stripped)
        if not m:
            continue
        rest = (m.group(1) if m.lastindex else "").strip().strip("*").strip()
        if rest:
            return rest
        if ":" in stripped:
            return stripped.split(":", 1)[-1].strip().strip("*").strip()
    first: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            if first:
                break
            continue
        if stripped.startswith("#") or stripped.lower().startswith("source:"):
            break
        first.append(stripped)
    return " ".join(first)


def synthesize_digest_tldr(items: list[dict], model: str) -> str:
    notes: list[str] = []
    for it in items:
        name = str(it.get("channel") or "").strip()
        title = str(it.get("title") or "").strip()
        extract = digest_item_extract(str(it.get("body") or ""))
        tldr_lines = [ln.strip() for ln in extract.splitlines() if _TLDR_LINE.match(ln.strip())]
        bit = "\n".join(tldr_lines) if tldr_lines else extract[:400]
        notes.append(f"SOURCE: {name}\nTITLE: {title}\n{bit}")
    packed = "\n\n".join(notes)
    user = (
        f"Today's sources, in order: {', '.join(digest_source_names(items))}\n\n"
        "Write one TL;DR covering the themes below. Do not invent facts.\n\n"
        + packed
    )
    for attempt in range(2):
        try:
            raw = chat(DIGEST_SYSTEM, user, model, max_tokens=DIGEST_MAX_TOKENS)
        except (SummarizerError, LlmError) as e:
            log(f"Digest TL;DR LLM failed ({e}); using on-disk TL;DRs.")
            return fallback_digest_tldr(items)
        text = _coerce_tldr_text(raw)
        if text and not digest_text_looks_truncated(text):
            return text
        log(f"Digest TL;DR attempt {attempt + 1} empty or truncated; retrying.")
    log("Digest TL;DR still truncated after retry; using on-disk TL;DRs.")
    return fallback_digest_tldr(items)


def synthesize_digest(items: list[dict], model: str) -> str:
    """Stitch on-disk extracts so a 2B cannot omit a source or hit num_predict.

    Earlier this function asked the LLM to rewrite every note with max_tokens=900.
    Notes for a 5-source day were under DIGEST_MAX_WORDS_SINGLE_PASS (3500), so
    map-reduce never ran. Ollama then silently stopped at num_predict mid-bullet
    and the truncated file was written as success.
    """
    if not items:
        raise SummarizerError("digest has no on-disk summaries")
    log(
        f"Assembling digest from {len(items)} on-disk extract(s) "
        f"({len(digest_source_names(items))} source(s)); LLM writes TL;DR only."
    )
    sections = assemble_digest_sections(items)
    tldr = synthesize_digest_tldr(items, model)
    if tldr.lower().startswith("tl;dr"):
        body = f"{tldr.strip()}\n\n{sections}"
    else:
        body = f"TL;DR: {tldr.strip()}\n\n{sections}"
    assert_digest_complete(body, items)
    return body


_DIGEST_TITLE_HEADING = re.compile(
    r"^(daily\s+digest(\s+\d{4}-\d{2}-\d{2})?|daily\s+analyst\s+debrief)$",
    re.I,
)
_TLDR_LINE = re.compile(r"^\*{0,2}\s*TL;DR\s*:?\s*\*{0,2}\s*(.*)$", re.I)
_DIGEST_YMD = re.compile(r"digest_(\d{8})", re.I)
_INLINE_BOLD = re.compile(r"(\*\*[^*]+\*\*)")
_TOPIC_LEAD = re.compile(r"^\*\*(.+?)\*\*\s*(.*)$")
_BULLET_LINE = re.compile(r"^[-*•]\s+(.*)$")
_HR_LINE = re.compile(r"^(-{3,}|\*{3,}|_{3,})$")
_SOURCE_SECTION_LINE = re.compile(
    r"^\*{0,2}\s*SOURCE\s*:\s*\*{0,2}\s*(.+?)\s*\*{0,2}\s*$",
    re.I,
)
_MD_ATX_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


def normalize_digest_source_headings(text: str) -> str:
    """Turn ``SOURCE: Foo`` / ``**SOURCE:** Foo`` lines into ``## Foo``.

    Existing ``## `` headings are left unchanged. Does not invent sources.
    """
    if not text:
        return text
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if _MD_ATX_HEADING.match(stripped):
            out.append(line)
            continue
        m = _SOURCE_SECTION_LINE.match(stripped)
        if m:
            name = m.group(1).strip().strip("*").strip()
            if name:
                out.append(f"## {name}")
                continue
        out.append(line)
    result = "\n".join(out)
    if text.endswith("\n"):
        result += "\n"
    return result


def _source_section_name(text: str) -> str | None:
    if not text or not str(text).strip():
        return None
    m = _SOURCE_SECTION_LINE.match(str(text).strip())
    if not m:
        return None
    name = m.group(1).strip().strip("*").strip()
    return name or None

_NAVY_HEX = "1B365D"
_EXEC_FILL = "F0F4F8"
_RULE_HEX = "C5CDD6"
_MUTED_HEX = "5B6570"


def _ymd_from_digest_name(name: str) -> str | None:
    m = _DIGEST_YMD.search(name)
    return m.group(1) if m else None


def _format_debrief_date(ymd: str) -> str:
    return datetime.strptime(ymd, "%Y%m%d").strftime("%d %B %Y")


def _ymd_dash(ymd: str) -> str:
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"


def _parse_digest_markdown(text: str, source_name: str | None = None) -> dict:
    """Split digest markdown into date, TL;DR, and per-channel blocks. Facts unchanged."""
    text = normalize_digest_source_headings(text or "")
    ymd = _ymd_from_digest_name(source_name or "")
    channels: list[dict] = []
    tldr_parts: list[str] = []
    current_name: str | None = None
    current_blocks: list[dict] = []
    in_tldr = False
    bullet_buf: list[str] = []

    def flush_bullets() -> None:
        nonlocal bullet_buf
        if not bullet_buf:
            return
        target = current_blocks if current_name is not None else None
        if target is not None:
            target.append({"type": "ul", "items": bullet_buf})
        elif in_tldr:
            tldr_parts.extend(bullet_buf)
        bullet_buf = []

    def start_channel(name: str) -> None:
        nonlocal current_name, current_blocks, in_tldr
        flush_bullets()
        if current_name is not None:
            channels.append({"name": current_name, "blocks": current_blocks})
        current_name = name
        current_blocks = []
        in_tldr = False

    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            flush_bullets()
            continue
        heading_m = _MD_ATX_HEADING.match(stripped)
        if heading_m:
            title = heading_m.group(2).strip()
            sourced = _source_section_name(title)
            if sourced:
                title = sourced
            date_in_title = re.search(r"(\d{4})-(\d{2})-(\d{2})", title)
            if date_in_title and not ymd:
                ymd = "".join(date_in_title.groups())
            if _DIGEST_TITLE_HEADING.match(title):
                continue
            if len(heading_m.group(1)) >= 2:
                start_channel(title)
                continue
            if current_name is None and not in_tldr:
                continue
            start_channel(title)
            continue
        sourced = _source_section_name(stripped)
        if sourced:
            start_channel(sourced)
            continue
        if _HR_LINE.match(stripped):
            flush_bullets()
            if current_name is not None:
                current_blocks.append({"type": "hr"})
            continue
        tldr_m = _TLDR_LINE.match(stripped)
        if tldr_m and current_name is None:
            flush_bullets()
            in_tldr = True
            rest = tldr_m.group(1).strip().strip("*").strip()
            if rest:
                tldr_parts.append(rest)
            continue
        bullet_m = _BULLET_LINE.match(stripped)
        if bullet_m:
            if current_name is None and not in_tldr:
                in_tldr = True
            bullet_buf.append(bullet_m.group(1).strip())
            continue
        flush_bullets()
        topic_m = _TOPIC_LEAD.match(stripped)
        if topic_m and current_name is not None:
            label = topic_m.group(1).strip().rstrip(":").strip()
            rest = topic_m.group(2).strip()
            if label:
                current_blocks.append({"type": "h3", "text": label})
            if rest:
                current_blocks.append({"type": "p", "text": rest})
            continue
        if current_name is not None:
            current_blocks.append({"type": "p", "text": stripped})
        else:
            in_tldr = True
            tldr_parts.append(stripped)

    flush_bullets()
    if current_name is not None:
        channels.append({"name": current_name, "blocks": current_blocks})
    if not ymd:
        ymd = as_ist(datetime.now(timezone.utc)).strftime("%Y%m%d")
    return {
        "ymd": ymd,
        "ymd_dash": _ymd_dash(ymd),
        "date_label": _format_debrief_date(ymd),
        "tldr": " ".join(tldr_parts).strip(),
        "channels": channels,
    }


def _require_docx():
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING, WD_TAB_ALIGNMENT
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Inches, Pt, RGBColor, Twips
    except ImportError as e:
        raise SummarizerError(
            "python-docx is required for the daily digest Word file. "
            "Install it with: pip install python-docx"
        ) from e
    return {
        "Document": Document,
        "WD_ALIGN_PARAGRAPH": WD_ALIGN_PARAGRAPH,
        "WD_LINE_SPACING": WD_LINE_SPACING,
        "WD_TAB_ALIGNMENT": WD_TAB_ALIGNMENT,
        "OxmlElement": OxmlElement,
        "qn": qn,
        "Inches": Inches,
        "Pt": Pt,
        "RGBColor": RGBColor,
        "Twips": Twips,
    }


def _docx_set_run_font(run, name: str, size_pt: float, *, bold=None, color=None, qn, OxmlElement) -> None:
    from docx.shared import Pt
    run.font.name = name
    run.font.size = Pt(size_pt)
    if bold is not None:
        run.bold = bold
    if color is not None:
        run.font.color.rgb = color
    rPr = run._element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rFonts.set(qn(attr), name)


def _docx_style_font(style, name: str, size_pt, *, bold=None, color=None, qn, OxmlElement, Pt) -> None:
    style.font.name = name
    style.font.size = Pt(size_pt)
    if bold is not None:
        style.font.bold = bold
    if color is not None:
        style.font.color.rgb = color
    rPr = style.element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.append(rFonts)
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rFonts.set(qn(attr), name)


def _docx_shade_cell(cell, fill: str, qn, OxmlElement) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    tcPr.append(shd)


def _docx_cell_margins(cell, *, top: int, bottom: int, left: int, right: int, qn, OxmlElement) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement("w:tcMar")
    for edge, val in (("top", top), ("left", left), ("bottom", bottom), ("right", right)):
        node = OxmlElement(f"w:{edge}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tcMar.append(node)
    tcPr.append(tcMar)


def _docx_cell_borders(cell, edges: dict, qn, OxmlElement) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    borders = OxmlElement("w:tcBorders")
    for edge in ("top", "left", "bottom", "right"):
        el = OxmlElement(f"w:{edge}")
        spec = edges.get(edge)
        if not spec:
            el.set(qn("w:val"), "nil")
        else:
            val, sz, color = spec
            el.set(qn("w:val"), val)
            el.set(qn("w:sz"), str(sz))
            el.set(qn("w:space"), "0")
            el.set(qn("w:color"), color)
        borders.append(el)
    tcPr.append(borders)


def _docx_table_full_width(table, qn, OxmlElement) -> None:
    tbl = table._tbl
    tblPr = tbl.tblPr
    if tblPr is None:
        tblPr = OxmlElement("w:tblPr")
        tbl.insert(0, tblPr)
    tblW = tblPr.find(qn("w:tblW"))
    if tblW is None:
        tblW = OxmlElement("w:tblW")
        tblPr.append(tblW)
    tblW.set(qn("w:w"), "5000")
    tblW.set(qn("w:type"), "pct")
    borders = tblPr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tblPr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = borders.find(qn(f"w:{edge}"))
        if el is None:
            el = OxmlElement(f"w:{edge}")
            borders.append(el)
        el.set(qn("w:val"), "nil")
        el.set(qn("w:sz"), "0")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "auto")


def _docx_para_bottom_border(paragraph, color: str, sz: str, qn, OxmlElement) -> None:
    pPr = paragraph._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), sz)
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), color)
    pBdr.append(bottom)
    pPr.append(pBdr)


def _docx_run_spacing(run, twips: int, qn, OxmlElement) -> None:
    rPr = run._element.get_or_add_rPr()
    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:val"), str(twips))
    rPr.append(spacing)


def _docx_add_page_field(paragraph, qn, OxmlElement) -> None:
    from docx.shared import Pt, RGBColor
    run = paragraph.add_run()
    run.font.name = "Calibri"
    run.font.size = Pt(8)
    run.font.color.rgb = RGBColor(0x5B, 0x65, 0x70)
    r = run._r
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = " PAGE "
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    r.append(begin)
    r.append(instr)
    r.append(end)


def _docx_add_markup_runs(paragraph, text: str, *, font: str, size_pt: float, color, qn, OxmlElement) -> None:
    parts = _INLINE_BOLD.split(text)
    for part in parts:
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) >= 4:
            run = paragraph.add_run(part[2:-2])
            _docx_set_run_font(
                run, "Calibri", size_pt, bold=True, color=color, qn=qn, OxmlElement=OxmlElement
            )
        else:
            run = paragraph.add_run(part)
            _docx_set_run_font(
                run, font, size_pt, bold=False, color=color, qn=qn, OxmlElement=OxmlElement
            )


def write_digest_docx(text: str, path: Path, *, source_name: str | None = None) -> Path:
    """Render digest markdown as a daily analyst-debrief Word document."""
    d = _require_docx()
    Document = d["Document"]
    WD_ALIGN_PARAGRAPH = d["WD_ALIGN_PARAGRAPH"]
    WD_LINE_SPACING = d["WD_LINE_SPACING"]
    WD_TAB_ALIGNMENT = d["WD_TAB_ALIGNMENT"]
    OxmlElement = d["OxmlElement"]
    qn = d["qn"]
    Inches = d["Inches"]
    Pt = d["Pt"]
    RGBColor = d["RGBColor"]

    navy = RGBColor(0x1B, 0x36, 0x5D)
    white = RGBColor(0xFF, 0xFF, 0xFF)
    body_color = RGBColor(0x22, 0x22, 0x22)
    muted = RGBColor(0x5B, 0x65, 0x70)
    text = normalize_digest_source_headings(text)
    parsed = _parse_digest_markdown(text, source_name)
    channels = parsed["channels"]
    channel_names = [c["name"] for c in channels]
    if channel_names:
        log(f"Digest sections ({len(channel_names)}): {', '.join(channel_names)}")
    else:
        log("Warning: no ## / SOURCE: sections found in digest markdown")

    doc = Document()
    body_el = doc.element.body
    for child in list(body_el):
        if child.tag != qn("w:sectPr"):
            body_el.remove(child)

    section = doc.sections[0]
    section.top_margin = Inches(0.7)
    section.bottom_margin = Inches(0.75)
    section.left_margin = Inches(0.85)
    section.right_margin = Inches(0.85)

    normal = doc.styles["Normal"]
    _docx_style_font(normal, "Calibri", 11, color=body_color, qn=qn, OxmlElement=OxmlElement, Pt=Pt)
    nf = normal.paragraph_format
    nf.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    nf.line_spacing = 1.12
    nf.space_before = Pt(0)
    nf.space_after = Pt(8)

    h2 = doc.styles["Heading 2"]
    _docx_style_font(h2, "Calibri", 14, bold=True, color=navy, qn=qn, OxmlElement=OxmlElement, Pt=Pt)
    h2f = h2.paragraph_format
    h2f.space_before = Pt(4)
    h2f.space_after = Pt(4)
    h2f.line_spacing = 1.08

    try:
        lb = doc.styles["List Bullet"]
        _docx_style_font(lb, "Calibri", 11, color=body_color, qn=qn, OxmlElement=OxmlElement, Pt=Pt)
        lbf = lb.paragraph_format
        lbf.left_indent = Inches(0.4)
        lbf.first_line_indent = Inches(-0.2)
        lbf.space_after = Pt(4)
        lbf.space_before = Pt(0)
        lbf.line_spacing = 1.12
    except KeyError:
        pass

    kw = dict(qn=qn, OxmlElement=OxmlElement)

    header = doc.add_table(rows=1, cols=1)
    _docx_table_full_width(header, **kw)
    hcell = header.cell(0, 0)
    _docx_shade_cell(hcell, _NAVY_HEX, **kw)
    _docx_cell_margins(hcell, top=140, bottom=140, left=160, right=160, **kw)
    _docx_cell_borders(hcell, {}, **kw)
    hp = hcell.paragraphs[0]
    hp.alignment = WD_ALIGN_PARAGRAPH.LEFT
    hp.paragraph_format.space_before = Pt(0)
    hp.paragraph_format.space_after = Pt(2)
    hp.paragraph_format.line_spacing = 1.08
    kicker = hp.add_run("DAILY ANALYST DEBRIEF")
    _docx_set_run_font(kicker, "Calibri", 16, bold=True, color=white, **kw)
    _docx_run_spacing(kicker, 80, **kw)
    date_p = hcell.add_paragraph()
    date_p.paragraph_format.space_before = Pt(0)
    date_p.paragraph_format.space_after = Pt(0)
    date_p.paragraph_format.line_spacing = 1.08
    date_run = date_p.add_run(f"{parsed['date_label']}  ·  IST")
    _docx_set_run_font(date_run, "Calibri", 11, bold=False, color=white, **kw)

    meta = doc.add_paragraph()
    meta.paragraph_format.space_before = Pt(10)
    meta.paragraph_format.space_after = Pt(12)
    meta.paragraph_format.line_spacing = 1.08
    n_ch = len(channel_names)
    ch_label = "channel" if n_ch == 1 else "channels"
    listed = "  ·  ".join(channel_names) if channel_names else "—"
    meta_text = f"{n_ch} {ch_label}  ·  {listed}"
    meta_run = meta.add_run(meta_text)
    _docx_set_run_font(meta_run, "Calibri", 9.5, color=muted, **kw)

    exec_tbl = doc.add_table(rows=1, cols=1)
    _docx_table_full_width(exec_tbl, **kw)
    ecell = exec_tbl.cell(0, 0)
    _docx_shade_cell(ecell, _EXEC_FILL, **kw)
    _docx_cell_margins(ecell, top=100, bottom=120, left=140, right=140, **kw)
    _docx_cell_borders(
        ecell,
        {"left": ("single", 18, _NAVY_HEX)},
        **kw,
    )
    label_p = ecell.paragraphs[0]
    label_p.paragraph_format.space_before = Pt(0)
    label_p.paragraph_format.space_after = Pt(4)
    label_p.paragraph_format.line_spacing = 1.08
    label_run = label_p.add_run("EXECUTIVE SUMMARY")
    _docx_set_run_font(label_run, "Calibri", 10, bold=True, color=navy, **kw)
    _docx_run_spacing(label_run, 60, **kw)
    body_p = ecell.add_paragraph()
    body_p.paragraph_format.space_before = Pt(0)
    body_p.paragraph_format.space_after = Pt(0)
    body_p.paragraph_format.line_spacing = 1.12
    tldr_text = parsed["tldr"] or "No executive summary in source notes."
    _docx_add_markup_runs(
        body_p,
        tldr_text,
        font="Calibri",
        size_pt=11,
        color=body_color,
        **kw,
    )

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(14)
    spacer.paragraph_format.space_after = Pt(2)
    spacer.paragraph_format.line_spacing = 1.0
    sec_run = spacer.add_run("CHANNEL BRIEFINGS")
    _docx_set_run_font(sec_run, "Calibri", 9, bold=True, color=muted, **kw)
    _docx_run_spacing(sec_run, 80, **kw)

    for i, ch in enumerate(channels):
        heading = doc.add_heading(ch["name"], level=2)
        heading.paragraph_format.space_before = Pt(10 if i else 4)
        heading.paragraph_format.space_after = Pt(2)
        _docx_para_bottom_border(heading, _RULE_HEX, "8", **kw)
        sub = doc.add_paragraph()
        sub.paragraph_format.space_before = Pt(2)
        sub.paragraph_format.space_after = Pt(8)
        sub.paragraph_format.line_spacing = 1.08
        sub_run = sub.add_run("Channel briefing")
        _docx_set_run_font(sub_run, "Calibri", 9, color=muted, **kw)

        for block in ch["blocks"]:
            if block["type"] == "hr":
                rule = doc.add_paragraph()
                rule.paragraph_format.space_before = Pt(4)
                rule.paragraph_format.space_after = Pt(8)
                _docx_para_bottom_border(rule, _RULE_HEX, "6", **kw)
                continue
            if block["type"] == "ul":
                for item in block["items"]:
                    bp = doc.add_paragraph(style="List Bullet")
                    bp.paragraph_format.left_indent = Inches(0.4)
                    bp.paragraph_format.first_line_indent = Inches(-0.2)
                    bp.paragraph_format.space_after = Pt(4)
                    bp.paragraph_format.line_spacing = 1.12
                    _docx_add_markup_runs(
                        bp,
                        item,
                        font="Calibri",
                        size_pt=11,
                        color=body_color,
                        **kw,
                    )
                continue
            para = doc.add_paragraph()
            para.paragraph_format.space_after = Pt(8)
            para.paragraph_format.line_spacing = 1.12
            _docx_add_markup_runs(
                para,
                block.get("text", ""),
                font="Calibri",
                size_pt=11,
                color=body_color,
                **kw,
            )

        if i < len(channels) - 1:
            rule = doc.add_paragraph()
            rule.paragraph_format.space_before = Pt(6)
            rule.paragraph_format.space_after = Pt(4)
            _docx_para_bottom_border(rule, _RULE_HEX, "12", **kw)

    footer = section.footer
    footer.is_linked_to_previous = False
    fp = footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.LEFT
    content_width = section.page_width - section.left_margin - section.right_margin
    fp.paragraph_format.tab_stops.add_tab_stop(content_width, WD_TAB_ALIGNMENT.RIGHT)
    foot_run = fp.add_run("Source: YouTube summarizer · not for redistribution")
    _docx_set_run_font(foot_run, "Calibri", 8, color=muted, **kw)
    tab_run = fp.add_run("\t")
    _docx_set_run_font(tab_run, "Calibri", 8, color=muted, **kw)
    page_label = fp.add_run("p. ")
    _docx_set_run_font(page_label, "Calibri", 8, color=muted, **kw)
    _docx_add_page_field(fp, **kw)

    doc.core_properties.title = f"Daily Analyst Debrief {parsed['date_label']}"
    doc.core_properties.subject = "YouTube daily digest"

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


_YAML_FRONTMATTER = re.compile(r"^---\s*\n.*?\n---\s*\n", re.S)
_BRIEF_TAG_LINE = re.compile(r"^#[A-Za-z][\w/-]*(?:\s+#[A-Za-z][\w/-]*)*$")


def _strip_yaml_frontmatter(text: str) -> str:
    if not text:
        return text
    m = _YAML_FRONTMATTER.match(text)
    return text[m.end() :] if m else text


def _parse_brief_markdown(text: str) -> dict:
    """Split analyst-brief markdown into date, BLUF bullets, and desk sections."""
    body = _strip_yaml_frontmatter(text or "")
    date_iso = None
    title = "Analyst Brief"
    bluf: list[str] = []
    sections: list[dict] = []
    current: dict | None = None
    bullet_buf: list[str] = []
    in_bluf = False

    def flush_bullets() -> None:
        nonlocal bullet_buf
        if not bullet_buf:
            return
        if current is not None:
            current["blocks"].append({"type": "ul", "items": list(bullet_buf)})
        bullet_buf = []

    def start_section(name: str) -> None:
        nonlocal current, in_bluf
        flush_bullets()
        if current is not None:
            sections.append(current)
        current = {"name": name, "blocks": []}
        in_bluf = False

    for raw in body.splitlines():
        stripped = raw.strip()
        if not stripped:
            flush_bullets()
            continue
        heading_m = _MD_ATX_HEADING.match(stripped)
        if heading_m:
            flush_bullets()
            level = len(heading_m.group(1))
            heading = heading_m.group(2).strip()
            date_m = re.search(r"(\d{4}-\d{2}-\d{2})", heading)
            if date_m and not date_iso:
                date_iso = date_m.group(1)
            if level == 1:
                title = heading or title
                in_bluf = False
                continue
            if level == 2:
                if re.match(r"bottom line up front\b", heading, re.I):
                    if current is not None:
                        sections.append(current)
                    current = None
                    in_bluf = True
                    continue
                start_section(heading)
                continue
            in_bluf = False
            if current is None:
                start_section(heading)
            else:
                current["blocks"].append({"type": "h3", "text": heading})
            continue
        bullet_m = _BULLET_LINE.match(stripped)
        if bullet_m:
            item = bullet_m.group(1).strip()
            if in_bluf:
                bluf.append(item)
            else:
                bullet_buf.append(item)
            continue
        flush_bullets()
        if in_bluf:
            bluf.append(stripped)
            continue
        if current is None:
            continue
        if _BRIEF_TAG_LINE.match(stripped):
            current["blocks"].append({"type": "tags", "text": stripped})
        else:
            current["blocks"].append({"type": "p", "text": stripped})

    flush_bullets()
    if current is not None:
        sections.append(current)
    if not date_iso:
        date_iso = as_ist(datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    ymd = date_iso.replace("-", "")
    return {
        "title": title,
        "date_iso": date_iso,
        "ymd": ymd,
        "date_label": _format_debrief_date(ymd) if len(ymd) == 8 and ymd.isdigit() else date_iso,
        "bluf": bluf,
        "sections": sections,
    }


def write_brief_docx(text: str, path: Path) -> Path:
    """Render analyst-brief markdown as Word, reusing digest docx helpers."""
    d = _require_docx()
    Document = d["Document"]
    WD_ALIGN_PARAGRAPH = d["WD_ALIGN_PARAGRAPH"]
    WD_LINE_SPACING = d["WD_LINE_SPACING"]
    WD_TAB_ALIGNMENT = d["WD_TAB_ALIGNMENT"]
    OxmlElement = d["OxmlElement"]
    qn = d["qn"]
    Inches = d["Inches"]
    Pt = d["Pt"]
    RGBColor = d["RGBColor"]

    navy = RGBColor(0x1B, 0x36, 0x5D)
    white = RGBColor(0xFF, 0xFF, 0xFF)
    body_color = RGBColor(0x22, 0x22, 0x22)
    muted = RGBColor(0x5B, 0x65, 0x70)
    parsed = _parse_brief_markdown(text)

    doc = Document()
    body_el = doc.element.body
    for child in list(body_el):
        if child.tag != qn("w:sectPr"):
            body_el.remove(child)

    section = doc.sections[0]
    section.top_margin = Inches(0.7)
    section.bottom_margin = Inches(0.75)
    section.left_margin = Inches(0.85)
    section.right_margin = Inches(0.85)

    normal = doc.styles["Normal"]
    _docx_style_font(normal, "Calibri", 11, color=body_color, qn=qn, OxmlElement=OxmlElement, Pt=Pt)
    nf = normal.paragraph_format
    nf.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    nf.line_spacing = 1.12
    nf.space_before = Pt(0)
    nf.space_after = Pt(8)

    h2 = doc.styles["Heading 2"]
    _docx_style_font(h2, "Calibri", 14, bold=True, color=navy, qn=qn, OxmlElement=OxmlElement, Pt=Pt)
    h2f = h2.paragraph_format
    h2f.space_before = Pt(4)
    h2f.space_after = Pt(4)
    h2f.line_spacing = 1.08

    try:
        h3 = doc.styles["Heading 3"]
        _docx_style_font(h3, "Calibri", 12, bold=True, color=navy, qn=qn, OxmlElement=OxmlElement, Pt=Pt)
        h3f = h3.paragraph_format
        h3f.space_before = Pt(8)
        h3f.space_after = Pt(2)
        h3f.line_spacing = 1.08
    except KeyError:
        pass

    try:
        lb = doc.styles["List Bullet"]
        _docx_style_font(lb, "Calibri", 11, color=body_color, qn=qn, OxmlElement=OxmlElement, Pt=Pt)
        lbf = lb.paragraph_format
        lbf.left_indent = Inches(0.4)
        lbf.first_line_indent = Inches(-0.2)
        lbf.space_after = Pt(4)
        lbf.space_before = Pt(0)
        lbf.line_spacing = 1.12
    except KeyError:
        pass

    kw = dict(qn=qn, OxmlElement=OxmlElement)

    header = doc.add_table(rows=1, cols=1)
    _docx_table_full_width(header, **kw)
    hcell = header.cell(0, 0)
    _docx_shade_cell(hcell, _NAVY_HEX, **kw)
    _docx_cell_margins(hcell, top=140, bottom=140, left=160, right=160, **kw)
    _docx_cell_borders(hcell, {}, **kw)
    hp = hcell.paragraphs[0]
    hp.alignment = WD_ALIGN_PARAGRAPH.LEFT
    hp.paragraph_format.space_before = Pt(0)
    hp.paragraph_format.space_after = Pt(2)
    hp.paragraph_format.line_spacing = 1.08
    kicker = hp.add_run("ANALYST BRIEF")
    _docx_set_run_font(kicker, "Calibri", 16, bold=True, color=white, **kw)
    _docx_run_spacing(kicker, 80, **kw)
    date_p = hcell.add_paragraph()
    date_p.paragraph_format.space_before = Pt(0)
    date_p.paragraph_format.space_after = Pt(0)
    date_p.paragraph_format.line_spacing = 1.08
    date_run = date_p.add_run(f"{parsed['date_label']}  ·  IST")
    _docx_set_run_font(date_run, "Calibri", 11, bold=False, color=white, **kw)

    exec_tbl = doc.add_table(rows=1, cols=1)
    _docx_table_full_width(exec_tbl, **kw)
    ecell = exec_tbl.cell(0, 0)
    _docx_shade_cell(ecell, _EXEC_FILL, **kw)
    _docx_cell_margins(ecell, top=100, bottom=120, left=140, right=140, **kw)
    _docx_cell_borders(
        ecell,
        {"left": ("single", 18, _NAVY_HEX)},
        **kw,
    )
    label_p = ecell.paragraphs[0]
    label_p.paragraph_format.space_before = Pt(0)
    label_p.paragraph_format.space_after = Pt(4)
    label_p.paragraph_format.line_spacing = 1.08
    label_run = label_p.add_run("BOTTOM LINE UP FRONT")
    _docx_set_run_font(label_run, "Calibri", 10, bold=True, color=navy, **kw)
    _docx_run_spacing(label_run, 60, **kw)
    bluf = parsed["bluf"] or ["No high-signal items parsed from today's digest."]
    for i, line in enumerate(bluf):
        bp = ecell.add_paragraph()
        bp.paragraph_format.space_before = Pt(0)
        bp.paragraph_format.space_after = Pt(2 if i < len(bluf) - 1 else 0)
        bp.paragraph_format.line_spacing = 1.12
        _docx_add_markup_runs(
            bp,
            f"• {line}",
            font="Calibri",
            size_pt=11,
            color=body_color,
            **kw,
        )

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(14)
    spacer.paragraph_format.space_after = Pt(2)
    spacer.paragraph_format.line_spacing = 1.0
    sec_run = spacer.add_run("DESK NOTES")
    _docx_set_run_font(sec_run, "Calibri", 9, bold=True, color=muted, **kw)
    _docx_run_spacing(sec_run, 80, **kw)

    for i, sec in enumerate(parsed["sections"]):
        heading = doc.add_heading(sec["name"], level=2)
        heading.paragraph_format.space_before = Pt(10 if i else 4)
        heading.paragraph_format.space_after = Pt(2)
        _docx_para_bottom_border(heading, _RULE_HEX, "8", **kw)

        for block in sec["blocks"]:
            if block["type"] == "h3":
                h = doc.add_heading(block.get("text", ""), level=3)
                h.paragraph_format.space_before = Pt(8)
                h.paragraph_format.space_after = Pt(2)
                continue
            if block["type"] == "ul":
                for item in block["items"]:
                    bp = doc.add_paragraph(style="List Bullet")
                    bp.paragraph_format.left_indent = Inches(0.4)
                    bp.paragraph_format.first_line_indent = Inches(-0.2)
                    bp.paragraph_format.space_after = Pt(4)
                    bp.paragraph_format.line_spacing = 1.12
                    _docx_add_markup_runs(
                        bp,
                        item,
                        font="Calibri",
                        size_pt=11,
                        color=body_color,
                        **kw,
                    )
                continue
            if block["type"] == "tags":
                tag_p = doc.add_paragraph()
                tag_p.paragraph_format.space_before = Pt(0)
                tag_p.paragraph_format.space_after = Pt(8)
                tag_p.paragraph_format.line_spacing = 1.08
                tag_run = tag_p.add_run(block.get("text", ""))
                _docx_set_run_font(tag_run, "Calibri", 9, color=muted, **kw)
                continue
            para = doc.add_paragraph()
            para.paragraph_format.space_after = Pt(8)
            para.paragraph_format.line_spacing = 1.12
            _docx_add_markup_runs(
                para,
                block.get("text", ""),
                font="Calibri",
                size_pt=11,
                color=body_color,
                **kw,
            )

        if i < len(parsed["sections"]) - 1:
            rule = doc.add_paragraph()
            rule.paragraph_format.space_before = Pt(6)
            rule.paragraph_format.space_after = Pt(4)
            _docx_para_bottom_border(rule, _RULE_HEX, "12", **kw)

    footer = section.footer
    footer.is_linked_to_previous = False
    fp = footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.LEFT
    content_width = section.page_width - section.left_margin - section.right_margin
    fp.paragraph_format.tab_stops.add_tab_stop(content_width, WD_TAB_ALIGNMENT.RIGHT)
    foot_run = fp.add_run("Source: CR_workflow analyst brief · not for redistribution")
    _docx_set_run_font(foot_run, "Calibri", 8, color=muted, **kw)
    tab_run = fp.add_run("\t")
    _docx_set_run_font(tab_run, "Calibri", 8, color=muted, **kw)
    page_label = fp.add_run("p. ")
    _docx_set_run_font(page_label, "Calibri", 8, color=muted, **kw)
    _docx_add_page_field(fp, **kw)

    doc.core_properties.title = parsed["title"] or f"Analyst Brief {parsed['date_label']}"
    doc.core_properties.subject = "Daily analyst brief"

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def find_latest_digest_md(save_root: Path) -> Path:
    files = [p for p in save_root.glob("digest_*.md") if p.is_file()]
    if not files:
        raise SummarizerError(f"No digest_*.md found in {save_root}")
    ymd, _ = digest_today_stamps()
    today = save_root / f"digest_{ymd}.md"
    if today.is_file():
        return today
    files.sort(key=lambda p: p.name)
    return files[-1]


def rebuild_digest_docx_from_md(args: argparse.Namespace) -> Path:
    """Rebuild the Word digest from existing markdown. Does not call OpenRouter."""
    save_root = Path(args.save_dir)
    spec = args.digest_docx
    if spec == "AUTO":
        md_path = find_latest_digest_md(save_root)
    else:
        md_path = Path(spec)
        if not md_path.is_file():
            alt = save_root / spec
            if alt.is_file():
                md_path = alt
            else:
                raise SummarizerError(f"Digest markdown not found: {spec}")
    log(f"Rebuilding Word digest from {md_path} (no re-summarization)")
    text = normalize_digest_source_headings(md_path.read_text(encoding="utf-8"))
    docx_path = md_path.with_suffix(".docx")
    if docx_path.exists():
        log(f"Overwriting existing {docx_path.name}")
    write_digest_docx(text, docx_path, source_name=md_path.name)
    log(f"Saved digest Word file: {docx_path}")
    log(
        f"Digest Word kept local (not sent to Telegram): {docx_path.name}. "
        "Telegram delivery is the analyst brief."
    )
    return docx_path


def build_and_deliver_digest(
    args: argparse.Namespace,
    channel_urls: list[str] | None,
) -> tuple[Path, Path] | None:
    if args.days < 1:
        raise SummarizerError("--days must be >= 1")
    save_root = Path(args.save_dir)
    content_day = content_date_from_args(args)
    items = collect_digest_items(
        save_root,
        args.days,
        channel_urls,
        content_day=content_day,
        lookback_days=args.days,
    )
    if not items:
        log("No on-disk summaries in the day window; digest not built.")
        return None
    channels = sorted({it["channel"] for it in items}, key=str.lower)
    log(
        f"Digest: {len(items)} video(s) from {len(channels)} source(s): "
        + ", ".join(channels)
    )
    log(f"Synthesizing daily digest with {args.model} ...")
    body = synthesize_digest(items, args.model)
    if content_day is not None:
        ymd, ymd_dash = digest_stamps_for(content_day)
    else:
        ymd, ymd_dash = digest_today_stamps()
    text = normalize_digest_source_headings(f"# Daily digest {ymd_dash}\n\n{body.strip()}\n")
    try:
        assert_digest_complete(text, items)
    except SummarizerError:
        log("ERROR: digest incomplete; not writing a partial file")
        raise
    save_root.mkdir(parents=True, exist_ok=True)
    md_path = save_root / f"digest_{ymd}.md"
    docx_path = save_root / f"digest_{ymd}.docx"
    if md_path.exists():
        log(f"Overwriting existing {md_path.name}")
    md_path.write_text(text, encoding="utf-8")
    log(f"Saved digest markdown: {md_path}")
    if docx_path.exists():
        log(f"Overwriting existing {docx_path.name}")
    write_digest_docx(text, docx_path, source_name=md_path.name)
    log(f"Saved digest Word file: {docx_path}")

    log(
        f"Digest kept local (not sent to Telegram): {md_path.name} + {docx_path.name}. "
        "Telegram delivery is the analyst brief."
    )
    return md_path, docx_path


# ----------------------------------- main ----------------------------------- #

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Summarize a YouTube video (or recent videos from a channel) and post to Telegram."
    )
    p.add_argument(
        "url",
        nargs="?",
        help="YouTube video URL/ID, or channel URL/@handle (omit when using --channels)",
    )
    p.add_argument(
        "--channels",
        metavar="FILE",
        help=(
            "Text file: one channel URL, @handle, or playlist URL per line "
            "(# comments / blanks ignored)"
        ),
    )
    p.add_argument(
        "--days",
        type=int,
        default=DEFAULT_LOOKBACK_DAYS,
        help=(
            f"Lookback length in days (default: {DEFAULT_LOOKBACK_DAYS}). "
            "For channel/playlist URLs this is a UTC rolling window; with "
            "--date / --ist-yesterday it is how many IST calendar days the window spans."
        ),
    )
    p.add_argument(
        "--ist-yesterday",
        action="store_true",
        help=(
            "Look back over IST calendar days ending with the previous one "
            "(midnight–midnight Asia/Kolkata, --days of them) instead of a UTC window."
        ),
    )
    p.add_argument(
        "--date",
        metavar="YYYY-MM-DD",
        default=None,
        help=(
            "IST content day to list/digest, i.e. the last day of the window "
            "(overrides --ist-yesterday; --days sets how many days it spans)."
        ),
    )
    p.add_argument(
        "--max-minutes",
        type=int,
        default=MAX_VIDEO_MINUTES,
        help=(
            f"Skip videos longer than this many minutes (default: {MAX_VIDEO_MINUTES}). "
            "Duration comes from yt-dlp; unknown duration is not skipped."
        ),
    )
    p.add_argument("--model", default=DEFAULT_MODEL, help=f"LLM model id (default: {DEFAULT_MODEL})")
    p.add_argument("--lang", default="en", help="Preferred caption language code (default: en)")
    p.add_argument("--no-telegram", action="store_true", help="Print to terminal instead of Telegram")
    p.add_argument(
        "--resolve-telegram-chat",
        action="store_true",
        help=(
            "List recent Telegram chat ids that messaged the bot (for TELEGRAM_CHAT_ID). "
            "Use after the recipient phone's Telegram account messages the bot once."
        ),
    )
    p.add_argument("--save-dir", default="summaries", help="Root folder for per-channel .md copies (default: ./summaries)")
    p.add_argument("--whisper-model", default=None, help="Override Groq or local Whisper model id")
    p.add_argument("--keep-audio", action="store_true", help="Keep the downloaded audio (debug)")
    p.add_argument(
        "--request-delay",
        type=float,
        default=REQUEST_DELAY_SECONDS,
        help=(
            f"Seconds to wait before each caption fetch in a channel batch "
            f"(default: {REQUEST_DELAY_SECONDS:g}). Overridden by --caption-delay."
        ),
    )
    p.add_argument(
        "--caption-delay",
        type=float,
        default=None,
        help=(
            "Seconds to wait before each caption fetch in a channel batch "
            f"(default: CAPTION_DELAY_SECONDS or --request-delay, currently {CAPTION_DELAY_SECONDS:g})"
        ),
    )
    p.add_argument(
        "--channel-delay",
        type=float,
        default=CHANNEL_DELAY_SECONDS,
        help=f"Seconds to wait between channels (default: {CHANNEL_DELAY_SECONDS:g})",
    )
    p.add_argument(
        "--max-retries",
        type=int,
        default=MAX_RETRIES,
        help=f"Retries on HTTP 429 / rate-limit (default: {MAX_RETRIES})",
    )
    p.add_argument(
        "--digest",
        action="store_true",
        help=(
            "Rebuild the combined digest from on-disk summaries in the --days window "
            "(or the IST days ending at --date / --ist-yesterday). "
            "(with --channels FILE, only those channels/playlists; otherwise scan "
            "summaries/<Source>/). Does not re-summarize videos."
        ),
    )
    p.add_argument(
        "--digest-docx",
        nargs="?",
        const="AUTO",
        metavar="FILE",
        help=(
            "Rebuild only the Word digest from an existing digest_YYYYMMDD.md "
            "(FILE, or today's/latest file in --save-dir if omitted). "
            "Does not call OpenRouter. Writes the .docx locally; does not send Telegram "
            "(the daily job sends the analyst brief only)."
        ),
    )
    p.add_argument(
        "--no-auto-digest",
        action="store_true",
        help="With --channels FILE, do not auto-build the daily digest after new summaries.",
    )
    args = p.parse_args()
    if args.date:
        try:
            parse_iso_date(args.date)
        except ValueError:
            p.error("--date must be YYYY-MM-DD")
    if args.resolve_telegram_chat:
        if args.url or args.channels or args.digest or args.digest_docx is not None:
            p.error("--resolve-telegram-chat does not take a URL, --channels, or --digest")
        return args
    if args.digest and args.digest_docx is not None:
        p.error("Use either --digest or --digest-docx, not both")
    if args.digest_docx is not None:
        if args.url:
            p.error("--digest-docx does not take a video/channel URL")
        return args
    if args.digest:
        if args.url:
            p.error("--digest does not take a video/channel URL; pass --channels FILE or omit")
        return args
    if bool(args.url) == bool(args.channels):
        if args.url and args.channels:
            p.error("Give either a positional URL or --channels FILE, not both")
        p.error(
            "Provide a video/channel URL, --channels FILE, --digest, --digest-docx, "
            "or --resolve-telegram-chat"
        )
    return args


def maybe_skip_video(
    video_id: str,
    title: str,
    channel_dir: Path,
    save_root: Path,
) -> Path | None:
    """If a summary for this video id already exists, ensure it lives in channel_dir."""
    existing = find_existing_summary(video_id, channel_dir, save_root)
    if existing is None:
        elsewhere = find_summary_in_other_folders(video_id, save_root, channel_dir)
        if elsewhere is not None:
            log(
                f"SKIP duplicate {video_id}: already summarized under "
                f"{elsewhere.parent.name}/{elsewhere.name}; not re-summarizing for "
                f"{channel_dir.name}"
            )
            return elsewhere
        return None
    try:
        already_placed = (
            existing.parent.resolve() == channel_dir.resolve()
            and video_id in existing.stem
        )
    except OSError:
        already_placed = video_id in existing.stem
    placed = existing if already_placed else ensure_in_channel_dir(
        existing, channel_dir, video_id, title
    )
    log(f"SKIP already summarized {video_id}: {placed}")
    return placed


def process_video(
    video_id: str,
    args: argparse.Namespace,
    *,
    channel_dir: Path,
    title_hint: str = "",
    upload_dt: datetime | None = None,
    duration_s: int | None = None,
    notify_telegram: bool = True,
) -> Path:
    """Captions/Whisper → summarize → save .md → Telegram or print. Returns the saved path.

    Duration must already have been checked by the caller when possible. This
    function refuses captions/Whisper/LLM when duration is known to exceed
    --max-minutes (no extra yt-dlp fetch here).
    """
    if duration_too_long(duration_s, args.max_minutes):
        mins = (duration_s or 0) / 60.0
        raise SummarizerError(
            f"video longer than {args.max_minutes} min ({mins:.0f} min); "
            "duration must be checked before summarization"
        )

    meta = fetch_metadata(video_id)
    title = meta["title"] or title_hint or video_id
    log(f"Video: {title}")

    t0 = time.perf_counter()
    transcript, source = fetch_transcript(
        video_id, args.lang, keep_audio=args.keep_audio
    )
    log(f"Captions/transcript wall {time.perf_counter() - t0:.1f}s via {source}")
    return save_summary_from_transcript(
        video_id,
        args,
        transcript=transcript,
        source=source,
        channel_dir=channel_dir,
        title_hint=title_hint,
        upload_dt=upload_dt,
        notify_telegram=notify_telegram,
        meta=meta,
    )


def save_summary_from_transcript(
    video_id: str,
    args: argparse.Namespace,
    *,
    transcript: str,
    source: str,
    channel_dir: Path,
    title_hint: str = "",
    upload_dt: datetime | None = None,
    notify_telegram: bool = True,
    meta: dict | None = None,
) -> Path:
    meta = meta or fetch_metadata(video_id)
    title = meta.get("title") or title_hint or video_id
    source_label = {
        "transcript-api": "captions",
        "yt-dlp": "yt-dlp-subs",
    }.get(source, source)

    word_count = len(transcript.split())
    log(f"Transcript ready via {source_label} ({word_count} words). Summarizing with {args.model} ...")
    t0 = time.perf_counter()
    author = meta.get("author") or ""
    n_bullets = bullet_target(word_count, reduce=word_count > effective_max_words_single_pass())
    last_user = single_pass_user(title, author, n_bullets, transcript)
    summary = summarize(transcript, title, author, args.model)
    log(f"LLM summarize wall {time.perf_counter() - t0:.1f}s ({word_count} words)")

    def _retry() -> str:
        return chat(
            FINAL_SYSTEM,
            last_user + "\n\nRedo. Start the first line with TL;DR: and follow the template exactly.",
            args.model,
            max_tokens=SUMMARY_MAX_TOKENS,
        )

    summary = finalize_summary(
        summary,
        transcript,
        origin=f"{video_id} ({title[:60]})",
        retry_fn=_retry,
    )

    byline = f" - {meta['author']}" if meta.get("author") else ""
    header = f"🎬 {title}{byline}\nhttps://youtu.be/{video_id}\n(summary via {source_label})\n\n"
    output = header + summary

    saved = save_local(output, title, channel_dir, video_id, upload_dt)
    log(f"Saved local copy: {saved}")

    if args.no_telegram:
        safe_print("\n" + output)
    elif not notify_telegram:
        log("Per-video Telegram skipped (daily job sends the analyst brief only).")
    elif send_telegram(output):
        log("Sent to Telegram.")
    else:
        log(telegram_not_configured_hint() + " Printing instead:")
        safe_print("\n" + output)
    return saved


def _pause_before_captions(args: argparse.Namespace) -> None:
    """Sleep before the caption API in a channel batch (not only after the LLM)."""
    cap = getattr(args, "caption_delay", None)
    if cap is None:
        delay = max(0.0, float(getattr(args, "request_delay", 0.0) or 0.0))
    else:
        delay = max(0.0, float(cap))
    if delay <= 0:
        return
    log(f"Waiting {delay:g}s before caption fetch ...")
    time.sleep(delay)


def _list_source_videos(
    args: argparse.Namespace,
    source_url: str,
    save_root: Path,
) -> tuple[list[dict], Path]:
    """List one channel or playlist and return (videos, destination folder)."""
    window = content_window_from_args(args)
    pid = playlist_id(source_url)
    if pid:
        videos, title = list_recent_playlist_videos(source_url, args.days, window=window)
        folder = channel_dir_for(save_root, playlist_folder_name(pid, title))
        folder.mkdir(parents=True, exist_ok=True)
        log(f"Playlist folder: {folder}")
        write_playlist_marker(folder, pid, title, playlist_url(source_url))
        return videos, folder

    slug = channel_slug(source_url)
    folder = channel_dir_for(save_root, slug)
    folder.mkdir(parents=True, exist_ok=True)
    log(f"Channel folder: {folder}")
    migrate_legacy_summaries(save_root, folder, slug)
    videos = list_recent_channel_videos(source_url, args.days, window=window)
    return videos, folder


def collect_one_channel(
    args: argparse.Namespace,
    channel_url: str,
    *,
    defer_telegram: bool = False,
    seen_video_ids: set[str] | None = None,
) -> tuple[list[VideoJob], dict[str, int]]:
    """Phase 1 for one channel or playlist: list + captions. No Whisper GPU, no LLM.

    `seen_video_ids` carries ids already queued earlier in this run so a video that
    appears in both a playlist and a channel is summarized once.
    """
    if args.days < 1:
        raise SummarizerError("--days must be >= 1")
    if args.max_minutes < 1:
        raise SummarizerError("--max-minutes must be >= 1")

    save_root = Path(args.save_dir)
    videos, channel_dir = _list_source_videos(args, channel_url, save_root)
    stats = {
        "matched": len(videos),
        "skipped_saved": 0,
        "skipped_too_long": 0,
        "skipped_duplicate": 0,
        "failed": 0,
    }
    jobs: list[VideoJob] = []
    if not videos:
        log("Nothing to summarize.")
        return jobs, stats

    for i, video in enumerate(videos, 1):
        log(f"[{i}/{len(videos)}] {video['id']}  {video['title']}")
        if seen_video_ids is not None:
            if video["id"] in seen_video_ids:
                stats["skipped_duplicate"] += 1
                log(
                    f"SKIP duplicate {video['id']}: already queued by an earlier "
                    f"source in this run; not queuing it again for {channel_dir.name}"
                )
                continue
            seen_video_ids.add(video["id"])
        already = maybe_skip_video(video["id"], video["title"], channel_dir, save_root)
        if already is not None:
            stats["skipped_saved"] += 1
            jobs.append(
                VideoJob(
                    video_id=video["id"],
                    channel_url=channel_url,
                    channel_dir=channel_dir,
                    title_hint=video["title"],
                    upload_dt=video.get("dt"),
                    saved_path=already,
                )
            )
            continue
        dur, reason = skip_too_long_reason(
            video["id"], video.get("duration"), args.max_minutes, video["title"]
        )
        if reason:
            stats["skipped_too_long"] += 1
            log(f"SKIP {video['id']}: {reason}")
            continue
        _pause_before_captions(args)
        job = VideoJob(
            video_id=video["id"],
            channel_url=channel_url,
            channel_dir=channel_dir,
            title_hint=video["title"],
            upload_dt=video.get("dt"),
            duration_s=dur,
            notify_telegram=not defer_telegram,
        )
        try:
            text, source, needs_whisper = acquire_transcript(video["id"], args.lang)
            job.transcript = text
            job.source = source
            job.needs_whisper = needs_whisper
        except RateLimitError as e:
            stats["failed"] += 1
            job.failed = str(e)
            log(f"SKIP rate-limit {video['id']}: {e}")
        except SummarizerError as e:
            stats["failed"] += 1
            job.failed = str(e)
            log(f"FAILED {video['id']}: {e}")
            append_runtime_error(
                "yt_summarize",
                f"{video['id']}: {e}",
                traceback.format_exc(),
            )
        except Exception as e:
            stats["failed"] += 1
            job.failed = f"{type(e).__name__}: {e}"
            log(f"FAILED {video['id']}: {job.failed}")
            append_runtime_error(
                "yt_summarize",
                f"{video['id']}: {job.failed}",
                traceback.format_exc(),
            )
        jobs.append(job)
    return jobs, stats


def collect_all_channels(args: argparse.Namespace) -> tuple[list[VideoJob], dict[str, int]]:
    """Phase 1: captions for every channel / playlist (no GPU)."""
    channels = parse_channels_file(Path(args.channels))
    log(f"{len(channels)} source(s) from {args.channels}")
    all_jobs: list[VideoJob] = []
    totals = {
        "matched": 0,
        "skipped_saved": 0,
        "skipped_too_long": 0,
        "skipped_duplicate": 0,
        "failed": 0,
    }
    seen_video_ids: set[str] = set()
    for i, ch in enumerate(channels):
        if i > 0:
            delay = max(0.0, float(args.channel_delay))
            if delay > 0:
                log(f"Waiting {delay:g}s before next source ...")
                time.sleep(delay)
        kind = "Playlist" if is_playlist_target(ch) else "Channel"
        log(f"=== {kind} {i + 1}/{len(channels)}: {ch} ===")
        jobs, stats = collect_one_channel(
            args, ch, defer_telegram=True, seen_video_ids=seen_video_ids
        )
        all_jobs.extend(jobs)
        for k, v in stats.items():
            totals[k] = totals.get(k, 0) + v
    if totals["skipped_duplicate"]:
        log(f"{totals['skipped_duplicate']} video(s) skipped as duplicates across sources.")
    return all_jobs, totals


def run_whisper_jobs(jobs: list[VideoJob], *, keep_audio: bool = False) -> None:
    """Phase 2: all queued Whisper jobs (GPU, Whisper only)."""
    queued = [j for j in jobs if j.needs_whisper and not j.failed and not j.saved_path]
    if not queued:
        log("Phase 2: no Whisper jobs queued.")
        return
    log(f"Phase 2: {len(queued)} Whisper job(s) (GPU: Whisper only).")
    for job in queued:
        try:
            log(f"Whisper {job.video_id} ...")
            job.transcript = filter_transcript(
                whisper_fallback(job.video_id, keep_audio=keep_audio),
                video_id=job.video_id,
                cues=None,
            )
            job.source = "whisper"
            job.needs_whisper = False
        except RateLimitError as e:
            job.failed = str(e)
            log(f"SKIP rate-limit {job.video_id}: {e}")
        except SummarizerError as e:
            job.failed = str(e)
            log(f"FAILED {job.video_id}: {e}")
            append_runtime_error(
                "yt_summarize",
                f"{job.video_id}: {e}",
                traceback.format_exc(),
            )
        except Exception as e:
            job.failed = f"{type(e).__name__}: {e}"
            log(f"FAILED {job.video_id}: {job.failed}")
            append_runtime_error(
                "yt_summarize",
                f"{job.video_id}: {job.failed}",
                traceback.format_exc(),
            )


def summarize_jobs(jobs: list[VideoJob], args: argparse.Namespace) -> tuple[int, int]:
    """Phase 3: summarize every job that has a transcript (GPU: Ollama only)."""
    pending = [
        j
        for j in jobs
        if j.transcript and not j.failed and j.saved_path is None
    ]
    log(f"Phase 3: summarizing {len(pending)} video(s) (GPU: Ollama / LLM only).")
    ok = 0
    failed = 0
    for job in pending:
        try:
            job.meta = fetch_metadata(job.video_id)
            job.saved_path = save_summary_from_transcript(
                job.video_id,
                args,
                transcript=job.transcript,
                source=job.source,
                channel_dir=job.channel_dir,
                title_hint=job.title_hint,
                upload_dt=job.upload_dt,
                notify_telegram=job.notify_telegram,
                meta=job.meta,
            )
            ok += 1
        except RateLimitError as e:
            failed += 1
            job.failed = str(e)
            log(f"SKIP rate-limit {job.video_id}: {e}")
        except SummarizerError as e:
            failed += 1
            job.failed = str(e)
            log(f"FAILED {job.video_id}: {e}")
            append_runtime_error(
                "yt_summarize",
                f"{job.video_id}: {e}",
                traceback.format_exc(),
            )
        except Exception as e:
            failed += 1
            job.failed = f"{type(e).__name__}: {e}"
            log(f"FAILED {job.video_id}: {job.failed}")
            append_runtime_error(
                "yt_summarize",
                f"{job.video_id}: {job.failed}",
                traceback.format_exc(),
            )
    skipped = sum(1 for j in jobs if j.saved_path is not None and not j.transcript)
    failed_total = sum(1 for j in jobs if j.failed)
    log(
        f"Channel run complete: {ok} summarized, {skipped} skipped (already saved), "
        f"{failed_total} failed, {len(jobs)} matched."
    )
    for job in jobs:
        if job.saved_path:
            log(f"  saved {job.saved_path}")
    worst = 1 if failed_total and ok == 0 and skipped == 0 else 0
    return worst, ok


def run_channel(
    args: argparse.Namespace,
    channel_url: str,
    *,
    defer_telegram: bool = False,
) -> tuple[int, int]:
    jobs, _stats = collect_one_channel(args, channel_url, defer_telegram=defer_telegram)
    run_whisper_jobs(jobs, keep_audio=args.keep_audio)
    unload_whisper()
    return summarize_jobs(jobs, args)


def run_channels_file(args: argparse.Namespace, *, auto_digest: bool | None = None) -> tuple[int, int]:
    log("Phase 1: captions for all channels (no GPU).")
    t1 = time.perf_counter()
    jobs, _totals = collect_all_channels(args)
    log(f"Phase 1 captions wall {time.perf_counter() - t1:.1f}s")
    log("Phase 2: queued Whisper jobs, then unload Whisper.")
    t2 = time.perf_counter()
    run_whisper_jobs(jobs, keep_audio=args.keep_audio)
    unload_whisper()
    log(f"Phase 2 whisper wall {time.perf_counter() - t2:.1f}s")
    log("Phase 3: summarize (Ollama / LLM).")
    t3 = time.perf_counter()
    worst, newly = summarize_jobs(jobs, args)
    log(f"Phase 3 summarize wall {time.perf_counter() - t3:.1f}s (newly={newly})")
    if auto_digest is None:
        auto_digest = not bool(getattr(args, "no_auto_digest", False))
    if newly >= 1 and auto_digest:
        channels = parse_channels_file(Path(args.channels))
        log(f"{newly} video(s) newly summarized this run; building daily digest ...")
        build_and_deliver_digest(args, channel_urls=channels)
    elif newly >= 1:
        log(f"{newly} video(s) newly summarized this run; auto daily digest skipped.")
    else:
        log("No videos newly summarized this run; skipping auto daily digest.")
    return worst, newly


def run_single_video(args: argparse.Namespace) -> int:
    video_id = extract_video_id(args.url)
    save_root = Path(args.save_dir)
    meta = fetch_metadata(video_id)
    slug = sanitize_folder_name(meta["author"] or "unknown")
    channel_dir = channel_dir_for(save_root, slug)
    channel_dir.mkdir(parents=True, exist_ok=True)
    already = maybe_skip_video(video_id, meta["title"] or video_id, channel_dir, save_root)
    if already is not None:
        if args.no_telegram:
            safe_print(already.read_text(encoding="utf-8", errors="replace"))
        return 0
    dur, reason = skip_too_long_reason(
        video_id, None, args.max_minutes, meta["title"] or video_id
    )
    if reason:
        log(f"SKIP {video_id}: {reason}")
        return 0
    process_video(
        video_id,
        args,
        channel_dir=channel_dir,
        title_hint=meta["title"],
        duration_s=dur,
    )
    return 0


def main() -> int:
    _configure_stdio()
    args = parse_args()
    if args.resolve_telegram_chat:
        return resolve_telegram_chat()
    if args.whisper_model:
        global GROQ_WHISPER_MODEL
        GROQ_WHISPER_MODEL = args.whisper_model.strip()
        os.environ["WHISPER_MODEL"] = GROQ_WHISPER_MODEL
    global MAX_RETRIES
    MAX_RETRIES = max(0, int(args.max_retries))
    if args.max_minutes < 1:
        raise SummarizerError("--max-minutes must be >= 1")
    window = content_window_from_args(args)
    if window is not None:
        args.content_window = window
        start, end = window
        log(
            f"IST content window: {as_ist(start).strftime('%Y-%m-%d')} "
            f"( {as_ist(start).strftime('%Y-%m-%d %H:%M')} – {as_ist(end).strftime('%Y-%m-%d %H:%M')} Asia/Kolkata )"
        )

    if args.digest_docx is not None:
        rebuild_digest_docx_from_md(args)
        return 0
    if args.digest:
        urls = parse_channels_file(Path(args.channels)) if args.channels else None
        build_and_deliver_digest(args, channel_urls=urls)
        return 0
    if args.channels:
        rc, _ = run_channels_file(args)
        return rc
    if is_listing_target(args.url):
        rc, _ = run_channel(args, args.url)
        return rc
    return run_single_video(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SummarizerError as e:
        safe_print(f"\nERROR: {e}", file=sys.stderr)
        record_job_failure("yt_summarize", str(e), traceback_text=traceback.format_exc())
        sys.exit(1)
    except KeyboardInterrupt:
        safe_print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        safe_print(f"\nERROR: {type(e).__name__}: {e}", file=sys.stderr)
        record_job_failure(
            "yt_summarize",
            f"{type(e).__name__}: {e}",
            traceback_text=traceback.format_exc(),
        )
        sys.exit(1)
